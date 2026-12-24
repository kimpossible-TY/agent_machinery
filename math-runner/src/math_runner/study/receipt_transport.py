"""Receipt transport policy shared by the collector and both generated readers."""
from ipaddress import IPv4Network
from secrets import token_urlsafe

TOKEN_BYTES = 24
TAILNET_NETWORK = IPv4Network("100.64.0.0/10")
TIMEOUT_MS = 10_000

# Keep these expansions stable for byte-for-byte replay of issued reader pages.
_ROUTE = r"""const phone=location.protocol==='http:'&&/^100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+$/.test(location.hostname);
const local=(phone||location.hostname==='127.0.0.1')&&location.protocol==='http:'&&!!location.port&&/^\/[a-zA-Z0-9_-]{@TOKEN_LENGTH@}$/.test(location.pathname);"""
_TIMER = """const controller=new AbortController(), timeout=setTimeout(()=>controller.abort(),@TIMEOUT@);"""
_FETCH = """const reply=await fetch(location.pathname,{method:'POST',body:@BODY@,credentials:'omit',
      cache:'no-store',redirect:'error',referrerPolicy:'no-referrer',headers:{'Content-Type':'application/json'},
      signal:controller.signal});"""
# The exact original behavior fetch is needed only to verify saved legacy bytes.
_LEGACY_FETCH = """const reply=await fetch(location.pathname,{method:'POST',body:receipt,credentials:'omit',
                       cache:'no-store',headers:{'Content-Type':'application/json'}});"""


def new_route():
    return "/" + token_urlsafe(TOKEN_BYTES)


def reader_transport(template, body, *, legacy=False):
    route = _ROUTE.replace("@TOKEN_LENGTH@", str((TOKEN_BYTES * 8 + 5) // 6))
    timer = _TIMER.replace("@TIMEOUT@", str(TIMEOUT_MS))
    fetch = _FETCH.replace("@BODY@", body)
    if body == "receipt":
        fetch = fetch.replace("\n      ", "\n        ")
    template = template.replace("/*RECEIPT_ROUTE*/", route)
    if legacy:
        return (template.replace("    /*RECEIPT_TIMER*/\n", "")
                .replace("/*RECEIPT_POST*/", _LEGACY_FETCH)
                .replace("finally{clearTimeout(timeout)}", ""))
    return (template.replace("/*RECEIPT_TIMER*/", timer)
            .replace("/*RECEIPT_POST*/", fetch))
