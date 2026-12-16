"""Uptime Kuma Push heartbeat; private URL, strict HTTPS, bounded response.

No redirects, proxy environment, URL logging, raw errors or shell commands.
Notification repeat/recovery policy is owned by Kuma, not heartbeat suppression.
"""

import http.client
import json
import re
import ssl
from urllib.parse import urlsplit, parse_qs, urlencode

from . import calendar_export as local
from .operational_backup import OperationsError


def load_url(path):
    with local._directory(path.parent,private=False) as fd:
        raw,_ = local._existing(fd,path.name)
    if raw is None or len(raw)>4096:raise OperationsError("kuma_configuration_invalid")
    return parse_url(json.loads(raw))


def parse_url(config):
    if not isinstance(config,dict) or set(config)!={"push_url"} or not isinstance(config["push_url"],str):
        raise OperationsError("kuma_configuration_invalid")
    url = urlsplit(config["push_url"])
    if (url.scheme!="https" or not url.hostname or url.username or url.password or url.fragment
            or not re.fullmatch(r"/(?:[A-Za-z0-9_.-]+/)*api/push/[A-Za-z0-9_-]{1,128}",url.path)
            or set(parse_qs(url.query,keep_blank_values=True)) - {"status","msg","ping"}
            or any(ord(c)<33 or ord(c)>126 for c in config["push_url"])):
        raise OperationsError("kuma_configuration_invalid")
    return url.hostname,url.port or 443,url.path


def push(endpoint,level,issues):
    # Only codes from the internal health reducer are allowed in messages.
    from .operations import ISSUE_LEVELS
    if level not in {"ok","warning","critical"} or set(issues)-set(ISSUE_LEVELS):
        raise OperationsError("invalid_health_payload")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    connection = http.client.HTTPSConnection(endpoint[0],endpoint[1],timeout=10,context=context)
    try:
        message = "OTTER healthy" if level=="ok" else "OTTER "+level+": "+",".join(sorted(issues))
        query = urlencode({"status":"up" if level=="ok" else "down","msg":message})
        connection.request("GET",endpoint[2]+"?"+query,headers={"Accept":"application/json"})
        response = connection.getresponse()
        raw = response.read(4097)
        if response.status != 200 or len(raw)>4096 or json.loads(raw).get("ok") is not True:
            raise OperationsError("kuma_push_not_acknowledged")
        return True
    except Exception:
        raise OperationsError("kuma_push_not_acknowledged") from None
    finally:connection.close()
