"""Outbound HTTP for model requests and the web_fetch tool.

Checking a URL and then letting urlopen resolve the name again is not enough: a DNS-rebinding host answers with a public
address for the check and with 127.0.0.1 or a LAN address for the connection. Here every connection resolves the name once,
refuses it if any address is not public, and connects to exactly that address. No proxy, and redirects are checked too.
"""
import http.client, ipaddress, json, socket, urllib.error, urllib.parse, urllib.request


def model_request(url, body, key):
    """Authorize only the configured endpoint. Redirects do not inherit the bearer token."""
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    if key:
        req.add_unredirected_header("Authorization", "Bearer " + key)
    return req


def is_public(addr):
    a = ipaddress.ip_address(addr)
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    return a.is_global and not (a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast or a.is_unspecified)


def public_url(u):
    """A quick check before fetching: http(s) and a host whose addresses are all public."""
    try:
        pr = urllib.parse.urlparse(u)
        if pr.scheme not in ("http", "https") or not pr.hostname:
            return False
        infos = socket.getaddrinfo(pr.hostname, pr.port, type=socket.SOCK_STREAM)
        return bool(infos) and all(is_public(sa[0]) for *_, sa in infos)
    except (OSError, ValueError):
        return False


def pinned_connect(address, timeout=None, source_address=None, *a, **kw):
    host, port = address
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"no addresses for {host}")
    for *_, sa in infos:
        if not is_public(sa[0]):
            raise OSError(f"{host} resolves to a non-public address")
    fam, typ, proto, _, sa = infos[0]
    s = socket.socket(fam, typ, proto)
    s.settimeout(timeout if isinstance(timeout, (int, float)) else 30)
    try:
        s.connect(sa)
    except Exception:
        s.close(); raise
    return s


class _PinHTTP(http.client.HTTPConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw); self._create_connection = pinned_connect


class _PinHTTPS(http.client.HTTPSConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw); self._create_connection = pinned_connect


class _PinHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PinHTTP, req)


class _PinHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PinHTTPS, req, context=getattr(self, "_context", None))


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(newurl):
            raise urllib.error.URLError("redirect to a non-public address refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _PinHTTPHandler, _PinHTTPSHandler, _SafeRedirect)
