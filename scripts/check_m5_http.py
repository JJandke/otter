"""Read-only loopback HTTPS probes; no redirects, feed output or live DNS.

Uses normal certificate verification, hostname checks and SNI. Production ports
are refused. Python 3.10+ standard library only.
"""

import argparse
import hashlib
import http.client
import json
import socket
import ssl

from m5_nginx import HOSTS, HTTP_PORT, TLS_PORT


class ProbeFailure(Exception):
    pass


class LocalHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, address, context):
        super().__init__(host, port, timeout=5, context=context)
        self.address = address

    def connect(self):
        raw = socket.create_connection((self.address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


class Probes:
    def __init__(self, *, address="127.0.0.1", http_port=HTTP_PORT, tls_port=TLS_PORT, cafile=None):
        if address not in {"127.0.0.1", "::1"} or any(
                type(p) is not int or not 1024 <= p <= 65535 for p in (http_port, tls_port)):
            raise ProbeFailure("loopback_high_ports_required")
        self.address, self.http_port, self.tls_port = address, http_port, tls_port
        self.context = ssl.create_default_context(cafile=cafile)
        self.count = 0

    def require(self, value, reason):
        self.count += 1
        if not value:
            raise ProbeFailure(reason)

    def request(self, host, method, path, *, headers=None, secure=True):
        if host not in HOSTS:
            raise ProbeFailure("unknown_probe_hostname")
        connection = (LocalHTTPS(host, self.tls_port, self.address, self.context) if secure else
                      http.client.HTTPConnection(self.address, self.http_port, timeout=5))
        try:
            connection.request(method, path, headers={"Host": host, **(headers or {})})
            response = connection.getresponse()
            body = response.read(64*1024*1024 + 1)
            if len(body) > 64*1024*1024:
                raise ProbeFailure("response_too_large")
            return response.status, {k.lower():v for k,v in response.getheaders()}, body
        finally:
            connection.close()

    def calendar(self, host, expected):
        code, headers, body = self.request(host, "GET", "/calendar.ics")
        self.require(code == 200 and "location" not in headers, "calendar_not_direct_200")
        self.require(hashlib.sha256(body).hexdigest() == expected, "calendar_digest_mismatch")
        self.require(body.startswith(b"BEGIN:VCALENDAR\r\n") and body.endswith(b"END:VCALENDAR\r\n"), "not_calendar_bytes")
        self.require(headers.get("content-type", "").lower().replace(" ", "") == "text/calendar;charset=utf-8", "calendar_mime")
        self.require(headers.get("cache-control") == "no-cache, must-revalidate", "calendar_cache_policy")
        self.require(headers.get("x-content-type-options") == "nosniff", "calendar_nosniff")
        self.require("inline;" in headers.get("content-disposition", ""), "calendar_disposition")
        self.require(not {"etag", "refresh"}.intersection(headers), "unsafe_client_cache_hint")
        code, head, empty = self.request(host, "HEAD", "/calendar.ics")
        self.require(code == 200 and empty == b"" and head.get("content-length") == str(len(body)), "calendar_head")
        code, query_headers, query = self.request(host,"GET","/calendar.ics?synthetic-probe=1")
        self.require(code == 200 and query == body and "location" not in query_headers, "calendar_query")
        for conditions in ({"If-Modified-Since":"Wed, 01 Jan 2098 00:00:00 GMT"},
                           {"If-None-Match":'"synthetic-old"'}, {"Range":"bytes=0-9"}):
            code, _, conditional = self.request(host, "GET", "/calendar.ics", headers=conditions)
            self.require(code == 200 and conditional == body, "calendar_conditional_or_range")
        self.require(self.request(host,"POST","/calendar.ics")[0] == 405, "calendar_mutation_exposed")
        return body

    def contract(self, expected, *, site=False):
        for host in HOSTS:
            self.calendar(host, expected)
            for method in ("GET", "HEAD"):
                code, headers, body = self.request(host, method, "/calendar.ics?synthetic-probe=1", secure=False)
                self.require(code == 301 and headers.get("location") ==
                    "https://" + host + ":" + str(self.tls_port) + "/calendar.ics?synthetic-probe=1", "http_redirect")
                if method == "HEAD":
                    self.require(body == b"", "redirect_head")
            for path in ("/update", "/nextlesson"):
                for method in ("GET", "HEAD", "POST"):
                    self.require(self.request(host, method, path)[0] == 410, "legacy_trigger_exposed")
            code, headers, _ = self.request(host, "GET", "/status")
            self.require(code == 404 and headers.get("cache-control") == "no-store", "unimplemented_status_exposed")
            for path in ("/.env", "/.git/config", "/data/otter.sqlite3", "/.m1-state/", "/backups/",
                         "/status.json", "/calendar.ics.bak", "/calendar.ics/", "/public/", "/site/",
                         "/assets/private.txt", "/assets/", "/unknown", "/nginx.conf"):
                self.require(self.request(host, "GET", path)[0] == 404, "unlisted_route_exposed")
            self.require(self.request(host,"GET","/calendar.ics",headers={"Host":"unlisted.invalid"})[0] == 404,
                         "unknown_host_exposed")
            self.require(self.request(host,"GET","/calendar.ics",headers={"Host":"unlisted.invalid"},secure=False)[0] == 404,
                         "unknown_http_host_redirected")
            for path, mime in (("/", "text/html"), ("/index.html", "text/html"),
                               ("/assets/site.css", "text/css"), ("/assets/site.js", "application/javascript"),
                               ("/favicon.svg", "image/svg+xml")):
                code, headers, _ = self.request(host, "GET", path)
                self.require(code == (200 if site else 404), "website_route_contract")
                if site:
                    self.require(headers.get("content-type", "").startswith(mime), "website_mime")
                    self.require(self.request(host,"HEAD",path)[0] == 200, "website_head")
                    self.require(self.request(host,"POST",path)[0] == 405, "website_mutation_exposed")
        return {"checks":self.count, "hosts":len(HOSTS), "tls_verification":True, "direct_ics":True,
                "address":self.address, "production_contacted":False, "website_present":site,
                "status_published":False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--address", choices=("127.0.0.1", "::1"), default="127.0.0.1")
    args = parser.parse_args(argv)
    try:
        if len(args.expected_sha256) != 64 or any(c not in "0123456789abcdef" for c in args.expected_sha256):
            raise ProbeFailure("invalid_expected_digest")
        result = Probes(address=args.address).contract(args.expected_sha256)
        print(json.dumps({"ok":True, **result}, sort_keys=True))
        return 0
    except ProbeFailure as error:
        reason = str(error)
    except ssl.SSLCertVerificationError:
        reason = "tls_certificate_or_hostname_invalid"
    except (OSError, ssl.SSLError, http.client.HTTPException):
        reason = "loopback_http_or_tls_failed"
    print(json.dumps({"ok":False, "reason":reason}, sort_keys=True))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
