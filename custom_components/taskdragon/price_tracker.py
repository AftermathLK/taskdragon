"""Price extraction, deal feeds and product lookups for the wishlist & price tracker.

Everything that leaves Home Assistant goes through :class:`GuardedFetcher`:

* only ``http``/``https`` on the standard ports, never credentials in the URL;
* host names must resolve to public addresses. :class:`PublicResolver` drops
  loopback, private, link-local, CGNAT and other non-global answers inside the
  connection itself, so neither a typed URL, a redirect (every hop is checked
  again) nor a DNS answer that changes between checks can reach the LAN or Home
  Assistant;
* a 10 second timeout, at most five redirects, a size cap applied after
  decompression, no cookies kept, and one request at a time per host with a gap
  in between.

Pages are parsed with BeautifulSoup's pure-Python parser (scripts never run) in
the executor, through a four-stage cascade: schema.org JSON-LD, product meta
tags, built-in selectors for large retailers, then (or first, when set) a CSS
selector the user supplied for a niche shop.

Deal radar reads the public Slickdeals RSS search and Reddit's JSON search for
deal subreddits; product lookups by UPC use UPCitemdb's free trial endpoint.
Only the search words or the barcode digits are sent.
"""

from __future__ import annotations

import asyncio
import codecs
import ipaddress
import json
import logging
import re
import socket
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote_plus, unquote, urlencode, urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from bs4 import BeautifulSoup

from .barcodes import BarcodeError, display_barcode, lookup_gtin, normalize_barcode
from .const import REDDIT_DEAL_SUBS, REDDIT_SEARCH_URL, SLICKDEALS_RSS_URL, UPCITEMDB_URL, VERSION

_LOGGER = logging.getLogger(__name__)

MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_FEED_BYTES = 1024 * 1024
MAX_REDIRECTS = 5
REQUEST_TIMEOUT_SECONDS = 10
HOST_GAP_SECONDS = 3.0
MAX_PRICE = 10_000_000
MAX_URL_LENGTH = 2048
MAX_SELECTOR_LENGTH = 300
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
}
API_USER_AGENT = f"TaskDragon/{VERSION} (Home Assistant integration; https://github.com/AftermathLK/taskdragon)"
# Names that only ever mean "somewhere on this network".
PRIVATE_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".home.arpa", ".corp", ".intranet", ".localdomain")
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
MAX_TRACKED_HOSTS = 512


class UnsafeUrl(ValueError):
    """The URL may not be fetched (wrong scheme, port, or a non-public host)."""


class FetchError(Exception):
    """A page or feed could not be fetched."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def blocked(self) -> bool:
        """The site refused an automated request (or asked to slow down)."""
        return self.status in (401, 403, 429, 503)


class LookupLimit(FetchError):
    """The product database's free daily allowance is used up."""


# ---------------------------------------------------------------------------
# URL safety
# ---------------------------------------------------------------------------
# IPv6 prefixes that carry an IPv4 address in their low 32 bits and are translated to it
# by a NAT64 gateway (RFC 6052 well-known prefix and RFC 8215 local-use prefix).
NAT64_NETWORKS = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def _public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Public unicast only; IPv6 forms that embed an IPv4 address are judged by that address."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None:
            return False
        elif any(ip in net for net in NAT64_NETWORKS):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def _public_host(host: str) -> bool:
    try:
        return _public_ip(ipaddress.ip_address(host.split("%", 1)[0]))
    except ValueError:
        return False


def check_url(url: Any) -> str:
    """Return ``url`` (trimmed) when it is a public http(s) address; raise :class:`UnsafeUrl` otherwise."""
    text = str(url or "").strip()
    if not text:
        raise UnsafeUrl("Enter a web address")
    if len(text) > MAX_URL_LENGTH:
        raise UnsafeUrl("That web address is too long")
    if any(ord(c) < 33 for c in text):
        raise UnsafeUrl("Web addresses can't contain spaces or control characters")
    parts = urlsplit(text)
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsafeUrl("Only http:// and https:// addresses can be tracked")
    if parts.username is not None or parts.password is not None:
        raise UnsafeUrl("Web addresses with a user name or password can't be tracked")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeUrl("That web address has no host name")
    try:
        port = parts.port
    except ValueError as err:
        raise UnsafeUrl("That web address has an invalid port") from err
    if port not in (None, 80, 443):
        raise UnsafeUrl("Only the standard web ports (80 and 443) can be tracked")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if not _public_ip(ip):
            raise UnsafeUrl("Addresses on your own network can't be tracked")
        return text
    if host == "localhost" or "." not in host or host.endswith(PRIVATE_SUFFIXES):
        raise UnsafeUrl("Addresses on your own network can't be tracked")
    return text


def check_selector(selector: Any) -> str | None:
    """Validate a user's custom price selector (``css`` or ``css@attribute``); None when blank."""
    text = str(selector or "").strip()
    if not text:
        return None
    if len(text) > MAX_SELECTOR_LENGTH:
        raise ValueError("That selector is too long")
    css, attr = _split_selector(text)
    if attr is not None and not re.match(r"^[A-Za-z_:][-A-Za-z0-9_:.]{0,63}$", attr):
        raise ValueError("The attribute after @ must be a plain attribute name, like content or data-price")
    try:
        BeautifulSoup("<p></p>", "html.parser").select_one(css)
    except Exception as err:  # noqa: BLE001 - the selector engine raises its own SelectorSyntaxError and ValueErrors
        raise ValueError("That isn't a valid CSS selector") from err
    return text


def _split_selector(text: str) -> tuple[str, str | None]:
    """``div.price@data-value`` -> (``div.price``, ``data-value``); an @ inside [...] is part of the CSS."""
    depth = 0
    for index in range(len(text) - 1, -1, -1):
        char = text[index]
        if char == "]":
            depth += 1
        elif char == "[":
            depth -= 1
        elif char == "@" and depth == 0:
            return text[:index].strip(), text[index + 1 :].strip() or None
    return text, None


class PublicResolver(AbstractResolver):
    """DNS resolution that only ever answers with public addresses."""

    def __init__(self) -> None:
        self._inner = aiohttp.ThreadedResolver()

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET) -> list[Any]:
        results = await self._inner.resolve(host, port, family)
        public = [result for result in results if _public_host(str(result["host"]))]
        if not public:
            raise OSError(f"{host} does not resolve to a public address")
        return public

    async def close(self) -> None:
        await self._inner.close()


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
@dataclass
class Page:
    url: str
    status: int
    body: bytes
    charset: str | None
    content_type: str
    truncated: bool = False


class GuardedFetcher:
    """The only way the tracker talks to the internet (see the module docstring)."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], aiohttp.ClientSession] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
        host_gap: float = HOST_GAP_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._session: aiohttp.ClientSession | None = None
        self._monotonic = monotonic
        self._sleep = sleep
        self._host_gap = host_gap
        self._host_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._host_last: OrderedDict[str, float] = OrderedDict()

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            if self._session_factory is not None:
                self._session = self._session_factory()
            else:
                connector = aiohttp.TCPConnector(resolver=PublicResolver(), limit=4, limit_per_host=1, ttl_dns_cache=300)
                self._session = aiohttp.ClientSession(
                    connector=connector,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
                    trust_env=False,
                )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _host_lock(self, host: str) -> asyncio.Lock:
        """The per-host lock; the least recently used idle hosts are forgotten past MAX_TRACKED_HOSTS."""
        lock = self._host_locks.get(host)
        if lock is None:
            lock = self._host_locks[host] = asyncio.Lock()
        self._host_locks.move_to_end(host)
        if len(self._host_locks) > MAX_TRACKED_HOSTS:
            for name in [n for n, held in self._host_locks.items() if not held.locked()][: len(self._host_locks) - MAX_TRACKED_HOSTS]:
                self._host_locks.pop(name, None)
                self._host_last.pop(name, None)
        return lock

    async def _wait_turn(self, host: str) -> None:
        last = self._host_last.get(host)
        if last is not None:
            wait = self._host_gap - (self._monotonic() - last)
            if wait > 0:
                await self._sleep(wait)

    async def get(self, url: str, *, headers: Mapping[str, str], max_bytes: int, truncate: bool = False) -> Page:
        """GET ``url``, following up to five redirects (each re-checked); raises :class:`FetchError`."""
        try:
            current = check_url(url)
        except UnsafeUrl as err:
            raise FetchError(str(err)) from err
        session = self._get_session()
        for _hop in range(MAX_REDIRECTS + 1):
            host = (urlsplit(current).hostname or "").lower()
            lock = self._host_lock(host)
            async with lock:
                await self._wait_turn(host)
                try:
                    async with session.get(current, headers=dict(headers), allow_redirects=False) as response:
                        self._host_last[host] = self._monotonic()
                        if response.status in REDIRECT_STATUSES:
                            location = response.headers.get("Location")
                            if not location:
                                raise FetchError(f"{host} sent a redirect without a destination", status=response.status)
                            try:
                                current = check_url(urljoin(current, location))
                            except UnsafeUrl as err:
                                raise FetchError(f"{host} redirected somewhere that can't be tracked: {err}") from err
                            continue
                        if response.status != 200:
                            raise FetchError(f"{host} answered {response.status}", status=response.status)
                        body, truncated = await _read_limited(response, max_bytes, truncate)
                        return Page(str(response.url), response.status, body, response.charset, response.content_type or "", truncated)
                except FetchError:
                    raise
                except asyncio.TimeoutError as err:
                    self._host_last[host] = self._monotonic()
                    raise FetchError(f"{host} took too long to answer") from err
                except (aiohttp.ClientError, OSError) as err:
                    self._host_last[host] = self._monotonic()
                    raise FetchError(f"{host} could not be reached") from err
        raise FetchError("The page redirected too many times")

    async def get_json(self, url: str, *, headers: Mapping[str, str] | None = None) -> Any:
        page = await self.get(url, headers={"User-Agent": API_USER_AGENT, "Accept": "application/json", **(headers or {})}, max_bytes=MAX_FEED_BYTES)
        try:
            return json.loads(page.body.decode(_codec(page.charset), errors="replace"))
        except ValueError as err:
            raise FetchError("The answer was not JSON") from err


def _codec(charset: str | None) -> str:
    """The response's charset when Python knows it, UTF-8 otherwise."""
    try:
        return codecs.lookup(charset or "utf-8").name
    except LookupError:
        return "utf-8"


async def _read_limited(response: aiohttp.ClientResponse, max_bytes: int, truncate: bool) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.content.iter_chunked(65536):
        total += len(chunk)
        if total > max_bytes:
            if not truncate:
                raise FetchError("The page is larger than allowed")
            chunks.append(chunk[: max_bytes - (total - len(chunk))])
            return b"".join(chunks), True
        chunks.append(chunk)
    return b"".join(chunks), False


# ---------------------------------------------------------------------------
# Prices and availability
# ---------------------------------------------------------------------------
_GAP = "[ \u00a0\u2007\u202f'\u2019]"
_AMOUNT = rf"\d{{1,3}}(?:(?:[.,]|{_GAP})\d{{3}})+(?:[.,]\d{{1,2}})?(?!\d)|\d+(?:[.,]\d+)?"
_PLAIN_AMOUNT = r"\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?(?!\d)|\d+(?:[.,]\d+)?"  # after a $: "$24 999 reviews" is 24
_CURRENCY_CODES = "USD|CAD|AUD|NZD|EUR|GBP|JPY|INR|KRW|MXN|CHF|SEK|NOK|DKK|PLN"
_PRICED_RE = re.compile(
    rf"(?:[$£]\s*(?P<dollar>{_PLAIN_AMOUNT})|(?:[€¥₹₩]|\b(?:{_CURRENCY_CODES})\b)\s*(?P<before>{_AMOUNT})"
    rf"|(?<![\d.,])(?P<after>{_AMOUNT})\s*(?:[€£¥₹₩$](?!\s*\d)|(?:{_CURRENCY_CODES})\b))"
)
_ANY_AMOUNT_RE = re.compile(rf"(?<![\d.,])(?P<any>{_AMOUNT})(?!\d|\s*%)")
# "$1,299 00": the cents in an element of their own.
_CENTS_APART_RE = re.compile(rf"^\D*(?P<whole>\d{{1,3}}(?:[.,]\d{{3}})+|\d+)\s+(?P<cents>\d{{2}})\s*(?:[$€£]\s*)?$")
_NOT_THE_PRICE_BEFORE = re.compile(r"\b(?:was|were|list(?: price)?|reg(?:ular(?:ly)?)?|msrp|rrp|orig(?:inal(?:ly)?)?|save[sd]?|saving|before|compare at)\b[\s.:]*$", re.IGNORECASE)
_NOT_THE_PRICE_AFTER = re.compile(r"^\s*(?:off|savings?|discount|rebate|coupon|gift card)\b", re.IGNORECASE)
_CURRENCY_SIGNS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR", "₩": "KRW"}
_IN_STOCK = {"instock", "in stock", "limitedavailability", "onlineonly", "instoreonly", "preorder", "presale", "backorder", "available", "in_stock", "true"}
_OUT_OF_STOCK = {"outofstock", "out of stock", "soldout", "sold out", "discontinued", "out_of_stock", "unavailable", "currently unavailable", "oos", "false"}


def _amount(raw: str, bare: bool) -> float | None:
    """One number as written in any country: 1,299.99, 1.299,99, 1 299,99, 1'299.00, 12,5."""
    raw = re.sub(_GAP, "", raw)
    comma, dot = raw.rfind(","), raw.rfind(".")
    if comma >= 0 and dot >= 0:
        raw = raw.replace(".", "").replace(",", ".") if comma > dot else raw.replace(",", "")
    elif comma >= 0 or dot >= 0:
        sep = "," if comma >= 0 else "."
        head, _, tail = raw.rpartition(sep)
        # Three digits after it make a thousands separator, except in "0.999" and in machine-written numbers ("1.299").
        thousands = len(tail) == 3 and head.strip("0") and (raw.count(sep) > 1 or sep == "," or not bare)
        raw = raw.replace(sep, "") if thousands else head.replace(sep, "") + "." + tail
    try:
        number = float(raw)
    except ValueError:
        return None
    return round(number, 2) if 0 < number < MAX_PRICE else None


def parse_price(value: Any) -> float | None:
    """A positive price from ``19.99``, ``"$1,299.99"``, ``"1.299,99 €"``, ``"3 for $10"`` or ``"Was $79 Now $49"``; None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return round(number, 2) if 0 < number < MAX_PRICE else None
    text = str(value or "").strip()[:200]
    apart = _CENTS_APART_RE.match(text)
    if apart:
        return _amount(re.sub(r"[.,]", "", apart.group("whole")) + "." + apart.group("cents"), True)
    # A number with a currency is the price; the 3 in "3 for $10" and the 20 in "Save 20%" are not.
    found = list(_PRICED_RE.finditer(text))
    prices = [m for m in found if not _NOT_THE_PRICE_BEFORE.search(text[: m.start()]) and not _NOT_THE_PRICE_AFTER.match(text[m.end():])]
    match = next(iter(prices or found), None) or _ANY_AMOUNT_RE.search(text)
    if match is None:
        return None
    raw = next(group for group in match.groups() if group)
    return _amount(raw, bare=raw == text)


def currency_from_text(text: Any) -> str | None:
    value = str(text or "")
    for sign, code in _CURRENCY_SIGNS.items():
        if sign in value:
            return code
    match = re.search(r"\b([A-Z]{3})\b", value)
    return match.group(1) if match else None


def normalize_availability(value: Any) -> bool | None:
    """True (can be bought now), False (sold out) or None (unknown) from schema.org URLs or shop wording."""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if not text:
        return None
    tail = text.rstrip("/").rsplit("/", 1)[-1]
    if tail in _IN_STOCK or text in _IN_STOCK:
        return True
    if tail in _OUT_OF_STOCK or text in _OUT_OF_STOCK:
        return False
    if re.search(r"\b(?:not|no longer|isn't|aren't|0|zero)\s+(?:\w+\s+){0,2}in stock\b|^(?:currently\s+)?(?:not|no longer)\s+(?:currently\s+)?available\W*$", text):
        return False
    if any(word in text for word in ("out of stock", "sold out", "unavailable", "no longer available", "discontinued")):
        return False
    if "in stock" in text or "add to cart" in text or "ships" in text:
        return True
    return None


@dataclass
class Extraction:
    price: float | None = None
    currency: str | None = None
    in_stock: bool | None = None
    method: str | None = None
    title: str | None = None
    image: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _types(node: Mapping[str, Any]) -> set[str]:
    raw = node.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    return {str(v).rsplit("/", 1)[-1] for v in values if isinstance(v, str)}


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _image_url(value: Any, base: str) -> str | None:
    for candidate in _as_list(value):
        if isinstance(candidate, Mapping):
            candidate = candidate.get("url") or candidate.get("contentUrl")
        if isinstance(candidate, str) and candidate.strip():
            absolute = urljoin(base, candidate.strip())
            if absolute.lower().startswith("https://"):
                return absolute[:MAX_URL_LENGTH]
    return None


@dataclass(frozen=True)
class _Quote:
    price: float
    currency: str | None
    in_stock: bool | None
    used: bool = False  # used, refurbished or damaged


# Prices in a priceSpecification that nobody pays.
_REFERENCE_PRICES = {"ListPrice", "StrikethroughPrice", "MSRP", "SRP", "InvoicePrice", "MinimumAdvertisedPrice"}


def _is_used(node: Mapping[str, Any]) -> bool:
    condition = " ".join(str(c) for c in _as_list(node.get("itemCondition")) if isinstance(c, str)).lower()
    return any(word in condition for word in ("used", "refurbished", "damaged", "renewed", "open box", "openbox"))


def _spec_price(specs: Any) -> tuple[float, str | None] | None:
    """The price to pay from a list of price specifications (a sale price before a plain one, never the list price)."""
    found = []
    for spec in _as_list(specs)[:50]:
        if not isinstance(spec, Mapping):
            continue
        price = parse_price(spec.get("price"))
        kind = str(spec.get("priceType") or "").rsplit("/", 1)[-1]
        if price is not None:
            found.append((kind in _REFERENCE_PRICES, kind != "SalePrice", price, spec.get("priceCurrency")))
    if not found:
        return None
    best = min(found, key=lambda f: f[:2])
    return best[2], best[3]


def _offer_quotes(offers: Any) -> list[_Quote]:
    quotes: list[_Quote] = []
    for offer in _as_list(offers)[:200]:
        if not isinstance(offer, Mapping):
            continue
        group = "AggregateOffer" in _types(offer)
        price = parse_price(offer.get("lowPrice")) if group else None
        if price is None:
            price = parse_price(offer.get("price"))
        currency = offer.get("priceCurrency")
        if price is None:
            spec = _spec_price(offer.get("priceSpecification"))
            if spec is not None:
                price, currency = spec[0], currency or spec[1]
        nested = _offer_quotes(offer.get("offers")) if group and offer.get("offers") else []
        # A range over new and used offers starts at a used one; the offers themselves say which is which.
        mixed = any(q.used for q in nested) and not all(q.used for q in nested)
        if price is not None and not mixed:
            quotes.append(_Quote(price, str(currency)[:8] if currency else None, normalize_availability(offer.get("availability")), _is_used(offer)))
        quotes.extend(nested)
    return quotes


def _best_quote(quotes: list[_Quote]) -> _Quote | None:
    """The cheapest new one that can be bought; a used one only counts when the page sells nothing else."""
    pool = [q for q in quotes if not q.used] or quotes
    pool = [q for q in pool if q.in_stock is not False] or pool
    return min(pool, key=lambda q: q.price, default=None)


def _jsonld_documents(soup: BeautifulSoup) -> Iterator[Any]:
    for tag in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        text = (tag.string or tag.get_text() or "").strip()
        if not text or len(text) > 2_000_000:
            continue
        text = re.sub(r"^\s*(<!--|//\s*<!\[CDATA\[)|(-->|//\s*\]\]>)\s*$", "", text).strip()
        try:
            yield json.loads(text)
        except ValueError:
            try:
                yield json.loads(re.sub(r",\s*([}\]])", r"\1", text))
            except ValueError:
                continue


_PRODUCT_TYPES = {"Product", "ProductGroup", "IndividualProduct", "ProductModel", "Vehicle"}
# Products under these keys are other products ("customers also bought").
_OTHER_PRODUCTS = {"isRelatedTo", "isSimilarTo", "isAccessoryOrSparePartFor", "isConsumableFor", "itemListElement", "isVariantOf", "hasVariant"}


@dataclass
class _PageData:
    products: list[Mapping[str, Any]] = field(default_factory=list)
    others: list[Mapping[str, Any]] = field(default_factory=list)
    offers: list[Mapping[str, Any]] = field(default_factory=list)  # not part of any product


def _collect(node: Any, data: _PageData, other: bool = False, in_product: bool = False, depth: int = 0, budget: list[int] | None = None) -> None:
    """Sort a page's structured data into its products, related products and loose offers (depth- and size-bounded)."""
    budget = budget if budget is not None else [5000]
    if depth > 14 or budget[0] <= 0:
        return
    if isinstance(node, list):
        for child in node:
            _collect(child, data, other, in_product, depth + 1, budget)
    elif isinstance(node, dict):
        budget[0] -= 1
        kinds = _types(node)
        if kinds & _PRODUCT_TYPES:
            (data.others if other else data.products).append(node)
            in_product = True
        elif kinds & {"Offer", "AggregateOffer"} and not in_product and not other:
            data.offers.append(node)
        for key, child in node.items():
            if isinstance(child, (list, dict)):
                _collect(child, data, other or key in _OTHER_PRODUCTS, in_product, depth + 1, budget)


def _product_quotes(product: Mapping[str, Any]) -> list[_Quote]:
    quotes = _offer_quotes(product.get("offers"))
    if not quotes and "ProductGroup" in _types(product):
        for variant in _as_list(product.get("hasVariant"))[:100]:
            if isinstance(variant, Mapping):
                quotes.extend(_offer_quotes(variant.get("offers")))
    return quotes


def _likeness(product: Mapping[str, Any], page_words: set[str], url: str) -> float:
    """How much a product looks like the one the page is about: its address, else its name in the page's title."""
    path = urlsplit(url).path.rstrip("/")
    for key in ("url", "@id"):
        link = product.get(key)
        if isinstance(link, str) and len(path) > 1 and urlsplit(urljoin(url, link)).path.rstrip("/") == path:
            return 2.0
    words = set(re.findall(r"[a-z0-9]+", str(product.get("name") or "").lower()))
    return len(words & page_words) / len(words) if words else 0.0


def _from_jsonld(soup: BeautifulSoup, base: str, out: Extraction) -> bool:
    data = _PageData()
    for document in _jsonld_documents(soup):
        _collect(document, data)
    title = " ".join(filter(None, (_meta(soup, ("property", "og:title")), soup.title.get_text() if soup.title else None)))
    page_words = set(re.findall(r"[a-z0-9]+", f"{title} {unquote(urlsplit(base).path)}".lower()))
    products = data.products or data.others
    likeness = {id(product): _likeness(product, page_words, base) for product in products}
    ranked = sorted(products, key=lambda product: -likeness[id(product)])  # stable: the first one listed wins a tie
    for product in ranked:
        # The page's own product without a price here: leave it to the page's tags, not to some other product.
        if likeness[id(product)] < 0.5 <= likeness[id(ranked[0])]:
            break
        out.title = out.title or _clean_text(product.get("name"))
        out.image = out.image or _image_url(product.get("image"), base)
        best = _best_quote(_product_quotes(product))
        if best is not None:
            out.price, out.currency, out.in_stock, out.method = best.price, best.currency, best.in_stock, "jsonld"
            return True
    best = _best_quote(_offer_quotes(data.offers))
    if best is not None:
        out.price, out.currency, out.in_stock, out.method = best.price, best.currency, best.in_stock, "jsonld"
        return True
    return False


def _meta(soup: BeautifulSoup, *pairs: tuple[str, str]) -> str | None:
    for attr, name in pairs:
        tag = soup.find("meta", attrs={attr: name})
        if tag is not None and tag.get("content"):
            return str(tag.get("content")).strip()
    return None


def _from_meta(soup: BeautifulSoup, out: Extraction) -> bool:
    price = parse_price(_meta(soup, ("property", "product:price:amount"), ("property", "og:price:amount"), ("name", "product:price:amount")))
    if price is None:
        tag = soup.select_one('[itemprop="price"]')
        if tag is not None:
            price = parse_price(tag.get("content") or tag.get_text(" ", strip=True))
    if price is None:
        label = (_meta(soup, ("name", "twitter:label1")) or "").lower()
        if "price" in label:
            price = parse_price(_meta(soup, ("name", "twitter:data1")))
    if price is None:
        return False
    out.price = price
    currency = _meta(soup, ("property", "product:price:currency"), ("property", "og:price:currency"))
    if not currency:
        tag = soup.select_one('[itemprop="priceCurrency"]')
        currency = (tag.get("content") or tag.get_text(strip=True)) if tag is not None else None
    out.currency = str(currency)[:8] if currency else out.currency
    availability = _meta(soup, ("property", "product:availability"), ("property", "og:availability"))
    if availability is None:
        tag = soup.select_one('[itemprop="availability"]')
        availability = (tag.get("href") or tag.get("content") or tag.get_text(strip=True)) if tag is not None else None
    out.in_stock = normalize_availability(availability)
    out.method = "meta"
    return True


@dataclass(frozen=True)
class RetailerRule:
    """Built-in selectors for a large retailer (tried in order)."""

    name: str
    domains: tuple[str, ...]
    price: tuple[str, ...] = ()
    availability: tuple[str, ...] = ()
    split_cents: bool = False  # the price is rendered as "$" "249" "97" in separate elements


RETAILERS: tuple[RetailerRule, ...] = (
    RetailerRule(
        "Amazon",
        ("amazon.com", "amazon.ca", "amazon.co.uk", "amazon.de", "amazon.fr", "amazon.it", "amazon.es", "amazon.com.au", "amazon.co.jp", "amazon.com.mx", "amazon.in"),
        price=(
            "#corePrice_feature_div .a-price .a-offscreen",
            "#corePriceDisplay_desktop_feature_div .a-price .a-offscreen",
            "#apex_desktop .a-price .a-offscreen",
            "#priceblock_dealprice",
            "#priceblock_ourprice",
            ".a-price .a-offscreen",
        ),
        availability=("#availability",),
    ),
    RetailerRule(
        "Best Buy",
        ("bestbuy.com", "bestbuy.ca"),
        price=('[data-testid="customer-price"] span', ".priceView-customer-price span", ".priceView-hero-price span"),
        availability=(".fulfillment-add-to-cart-button button", "button.add-to-cart-button"),
    ),
    RetailerRule(
        "Walmart",
        ("walmart.com", "walmart.ca"),
        price=('[itemprop="price"]', 'span[data-automation-id="product-price"] span', '[data-testid="price-wrap"] span'),
        availability=('[data-automation-id="atc"]', '[data-testid="add-to-cart-section"]'),
    ),
    RetailerRule("Target", ("target.com",), price=('[data-test="product-price"]', '[data-test="product-price-sale"]'), availability=('[data-test="fulfillment-cell-shipping"]',)),
    RetailerRule("Home Depot", ("homedepot.com", "homedepot.ca"), price=(".price-format__main-price", '[data-testid="price-format"]'), split_cents=True),
    RetailerRule("Lowe's", ("lowes.com", "lowes.ca"), price=('[data-testid="product-price"]', ".main-price", ".final-price")),
    RetailerRule("Menards", ("menards.com",), price=("#itemFinalPrice@data-final-price", "#itemFinalPrice", ".itemFinalPrice")),
    RetailerRule("Newegg", ("newegg.com", "newegg.ca"), price=(".product-buy-box .price-current", ".price-current")),
    RetailerRule("B&H", ("bhphotovideo.com",), price=('[data-selenium="pricingPrice"]',), availability=('[data-selenium="stockStatus"]',)),
    RetailerRule("Costco", ("costco.com", "costco.ca"), price=('[automation-id="productPriceOutput"]', ".your-price .value")),
    RetailerRule("eBay", ("ebay.com", "ebay.ca", "ebay.co.uk"), price=(".x-price-primary span.ux-textspans", "#prcIsum")),
    RetailerRule("Micro Center", ("microcenter.com",), price=("#pricing@content", "#pricing")),
    RetailerRule("Kohl's", ("kohls.com",), price=(".pdpprice-row2-main-text",)),
    RetailerRule("Staples", ("staples.com",), price=(".price-info__final_price_sku",)),
)
_RETAILER_NAMES = {
    "adorama.com": "Adorama", "apple.com": "Apple", "dell.com": "Dell", "lenovo.com": "Lenovo", "etsy.com": "Etsy",
    "rei.com": "REI", "samsclub.com": "Sam's Club", "officedepot.com": "Office Depot", "gamestop.com": "GameStop",
    "macys.com": "Macy's", "wayfair.com": "Wayfair", "ikea.com": "IKEA", "harborfreight.com": "Harbor Freight",
    "acehardware.com": "Ace Hardware", "tractorsupply.com": "Tractor Supply", "cabelas.com": "Cabela's",
    "basspro.com": "Bass Pro Shops", "dickssportinggoods.com": "Dick's", "chewy.com": "Chewy", "zappos.com": "Zappos",
    "nordstrom.com": "Nordstrom", "lego.com": "LEGO", "nintendo.com": "Nintendo", "playstation.com": "PlayStation",
    "aliexpress.com": "AliExpress", "temu.com": "Temu", "bestbuy.ca": "Best Buy", "canadiantire.ca": "Canadian Tire",
}


def _registrable(host: str) -> str:
    parts = host.lower().rstrip(".").split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "net", "org"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def retailer_rule(url: str) -> RetailerRule | None:
    host = (urlsplit(url).hostname or "").lower()
    for rule in RETAILERS:
        if any(host == domain or host.endswith("." + domain) for domain in rule.domains):
            return rule
    return None


def retailer_name(url: str) -> str:
    """A friendly store name for a product URL ("Best Buy", "Home Depot", or the site's own name)."""
    rule = retailer_rule(url)
    if rule is not None:
        return rule.name
    host = (urlsplit(url).hostname or "").lower()
    base = _registrable(host)
    if base in _RETAILER_NAMES:
        return _RETAILER_NAMES[base]
    label = base.split(".", 1)[0]
    return label[:1].upper() + label[1:] if label else "Store"


def _select_value(soup: BeautifulSoup, spec: str, split_cents: bool = False) -> str | None:
    css, attr = _split_selector(spec)
    try:
        tag = soup.select_one(css)
    except Exception:  # noqa: BLE001 - a stored selector that no longer parses just finds nothing
        return None
    if tag is None:
        return None
    if attr:
        value = tag.get(attr)
        return " ".join(value) if isinstance(value, list) else (str(value) if value is not None else None)
    if split_cents:
        numbers = [part.strip(".") for part in tag.stripped_strings if re.fullmatch(r"\.?(?:\d{1,3}(?:,\d{3})+|\d+)\.?", part)]
        if len(numbers) >= 2 and len(numbers[1]) == 2:
            return numbers[0].replace(",", "") + "." + numbers[1]
    if tag.name == "meta":
        return str(tag.get("content") or "")
    return tag.get("content") or tag.get_text(" ", strip=True)


def _from_selectors(soup: BeautifulSoup, specs: Iterable[str], out: Extraction, method: str, split_cents: bool = False) -> bool:
    for spec in specs:
        text = _select_value(soup, spec, split_cents)
        price = parse_price(text)
        if price is not None:
            out.price = price
            out.currency = out.currency or currency_from_text(text)
            out.method = method
            return True
    return False


def _clean_text(value: Any, limit: int = 300) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s+", " ", value).strip()
    return text[:limit] or None


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


_TITLE_SEP = r"\s*(?:\||–|—|:|\s-)\s+"


def product_name(title: Any, url: str) -> str | None:
    """A page title without the store's name around it ("Amazon.com: X" and "X | Best Buy" become "X")."""
    text = _clean_text(title, 300)
    if not text:
        return None
    base = _registrable((urlsplit(url).hostname or "").lower())
    stores = {_squash(retailer_name(url)), _squash(base), _squash(base.split(".", 1)[0])} - {""}

    def is_store(part: str) -> bool:
        squashed = _squash(part)
        return squashed in stores or squashed.removeprefix("the") in stores

    for _ in range(2):
        seps = list(re.finditer(_TITLE_SEP, text))
        if seps and is_store(text[seps[-1].end():]):
            text = text[: seps[-1].start()].strip()
        elif seps and is_store(text[: seps[0].start()]):
            text = text[seps[0].end():].strip()
        else:
            break
    # A bare store name ("Amazon.com" on a robot check) says nothing about the product.
    return None if is_store(text) else text[:200] or None


def name_from_url(url: str) -> str | None:
    """A rough product name from a link's slug ("/Inovelli-Fan-Switch/dp/B0…" → "Inovelli Fan Switch"), for stores that block the lookup."""
    best: list[str] = []
    for segment in unquote(urlsplit(url).path).split("/"):
        segment = re.sub(r"\.(?:html?|php|aspx?|p)$", "", segment, flags=re.IGNORECASE)
        words = [word for word in re.split(r"[-_+\s]+", segment) if word]
        if len(words) >= 2 and sum(c.isalpha() for c in segment) >= 6 and len(words) > len(best):
            best = words
    text = _clean_text(" ".join(best), 200)
    if text and text == text.lower():
        text = " ".join(word[:1].upper() + word[1:] for word in text.split())
    return text


def extract_offer(body: bytes, url: str, charset: str | None = None, custom_selector: str | None = None) -> Extraction:
    """Price, currency, availability, title and image from a product page (blocking; run in the executor)."""
    soup = BeautifulSoup(body, "html.parser", from_encoding=charset)
    for tag in soup(["style", "svg", "noscript", "iframe"]):
        tag.decompose()
    out = Extraction()
    found = False
    if custom_selector:
        found = _from_selectors(soup, (custom_selector,), out, "custom")
    if not found:
        found = _from_jsonld(soup, url, out)
    if not found:
        found = _from_meta(soup, out)
    rule = retailer_rule(url)
    if not found and rule is not None:
        found = _from_selectors(soup, rule.price, out, "retailer", rule.split_cents)
    if out.in_stock is None and rule is not None:
        for spec in rule.availability:
            text = _select_value(soup, spec)
            if text:
                out.in_stock = normalize_availability(text)
                if out.in_stock is not None:
                    break
    out.title = out.title or _clean_text(_meta(soup, ("property", "og:title"), ("name", "twitter:title"))) or _clean_text(soup.title.string if soup.title else None)
    out.image = out.image or _image_url(_meta(soup, ("property", "og:image"), ("property", "og:image:secure_url"), ("name", "twitter:image")), url)
    if out.currency:
        out.currency = str(out.currency).strip().upper()[:8] or None
    return out


# ---------------------------------------------------------------------------
# Deal radar
# ---------------------------------------------------------------------------
_STOP_WORDS = frozenset({"the", "a", "an", "and", "or", "for", "with", "of", "to", "in", "on", "new"})
_DEAL_PRICE_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?")


@dataclass
class Deal:
    source: str
    title: str
    url: str
    discussion_url: str | None = None
    price: float | None = None
    posted_at: str | None = None

    def as_row(self) -> dict[str, Any]:
        return asdict(self)


def query_tokens(query: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", str(query or "").lower())
    return [t for t in dict.fromkeys(tokens) if t not in _STOP_WORDS and (len(t) > 1 or t.isdigit())][:8]


def matches_query(title: str, tokens: list[str]) -> bool:
    """Every search word appears in the title (a word may be the start of a longer one: monitor ~ monitors)."""
    if not tokens:
        return False
    words = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", title.lower())
    return all(any(word == token or word.startswith(token) for word in words) for token in tokens)


_DEAL_EXTRA_AFTER = re.compile(r"^\+?\s*(?:off|gift\s*card|gc|e-?gc|credits?|rebate|cash\s?back|back|coupon|savings?|discount|shipping|s&h)\b", re.IGNORECASE)
_DEAL_EXTRA_BEFORE = re.compile(
    r"(?:\$\s?[\d.,]+\s+off|\b(?:save|saves|saving|was|reg\.?|list|msrp|orig(?:inally)?\.?|orders?|spend|over|minimum|min\.?))\s*(?:of\s+|over\s+|up\s+to\s+)?$",
    re.IGNORECASE,
)


def first_dollar_price(text: str) -> float | None:
    """The price in a deal title: the 499 in "Buy 1 get $10 GC: TV $499", and nothing in "$5 off $50"."""
    text = text or ""
    for match in _DEAL_PRICE_RE.finditer(text):
        if _DEAL_EXTRA_AFTER.match(text[match.end():]) or _DEAL_EXTRA_BEFORE.search(text[: match.start()]):
            continue
        cents = (match.group(2) or "").ljust(2, "0")
        return parse_price(f"{match.group(1).replace(',', '')}.{cents}")
    return None


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def slickdeals_url(query: str) -> str:
    params = {"mode": "frontpage", "searcharea": "deals", "searchin": "first", "rss": "1", "q": query}
    return SLICKDEALS_RSS_URL + "?" + urlencode(params)


def reddit_url(query: str, subs: Iterable[str] = REDDIT_DEAL_SUBS) -> str:
    params = {"q": query, "restrict_sr": "1", "sort": "new", "t": "month", "limit": "25"}
    return REDDIT_SEARCH_URL.format(subs="+".join(subs)) + "?" + urlencode(params)


def parse_rss_deals(body: bytes, source: str = "slickdeals") -> list[Deal]:
    """Items of an RSS 2.0 feed; documents with a DTD or entities are refused outright."""
    head = body[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in body.upper():
        raise ValueError("Feeds with a document type declaration are not read")
    root = ET.fromstring(body)
    deals: list[Deal] = []
    for item in root.iter("item"):
        title = _clean_text(item.findtext("title"), 300)
        link = (item.findtext("link") or "").strip()
        if not title or not link.lower().startswith(("https://", "http://")):
            continue
        posted = None
        raw_date = item.findtext("pubDate")
        if raw_date:
            try:
                posted = _iso(parsedate_to_datetime(raw_date))
            except (TypeError, ValueError):
                posted = None
        description = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
        price = first_dollar_price(title) or first_dollar_price(description)
        deals.append(Deal(source=source, title=title, url=link[:MAX_URL_LENGTH], discussion_url=link[:MAX_URL_LENGTH], price=price, posted_at=posted))
        if len(deals) >= 50:
            break
    return deals


def parse_reddit_deals(payload: Any) -> list[Deal]:
    """Posts of a Reddit listing; NSFW, pinned and removed posts are skipped."""
    deals: list[Deal] = []
    children = (((payload or {}).get("data") or {}).get("children") or []) if isinstance(payload, Mapping) else []
    for child in children[:100]:
        data = child.get("data") if isinstance(child, Mapping) else None
        if not isinstance(data, Mapping) or data.get("over_18") or data.get("stickied") or data.get("removed_by_category"):
            continue
        title = _clean_text(data.get("title"), 300)
        permalink = str(data.get("permalink") or "")
        if not title or not permalink.startswith("/r/"):
            continue
        discussion = "https://www.reddit.com" + permalink[:500]
        link = str(data.get("url_overridden_by_dest") or data.get("url") or "")
        host = (urlsplit(link).hostname or "").lower()
        if not link.lower().startswith(("https://", "http://")) or host.endswith(("reddit.com", "redd.it")):
            link = discussion
        created = data.get("created_utc")
        posted = _iso(datetime.fromtimestamp(float(created), UTC)) if isinstance(created, (int, float)) else None
        deals.append(Deal(source="reddit", title=title, url=link[:MAX_URL_LENGTH], discussion_url=discussion, price=first_dollar_price(title), posted_at=posted))
    return deals


def filter_deals(deals: Iterable[Deal], query: str, max_price: float | None) -> list[Deal]:
    tokens = query_tokens(query)
    out = []
    for deal in deals:
        if not matches_query(deal.title, tokens):
            continue
        if max_price is not None and deal.price is not None and deal.price > max_price:
            continue
        out.append(deal)
    return out


# ---------------------------------------------------------------------------
# Product lookup by barcode
# ---------------------------------------------------------------------------
def search_links(query: str) -> list[dict[str, str]]:
    """One-tap searches for a UPC or model number at big online stores."""
    q = quote_plus(str(query or "").strip()[:120])
    if not q:
        return []
    return [
        {"name": "Amazon", "url": f"https://www.amazon.com/s?k={q}"},
        {"name": "Walmart", "url": f"https://www.walmart.com/search?q={q}"},
        {"name": "Best Buy", "url": f"https://www.bestbuy.com/site/searchpage.jsp?st={q}"},
        {"name": "Target", "url": f"https://www.target.com/s?searchTerm={q}"},
        {"name": "Google Shopping", "url": f"https://www.google.com/search?tbm=shop&q={q}"},
        {"name": "CamelCamelCamel", "url": f"https://camelcamelcamel.com/search?sq={q}"},
    ]


def parse_upcitemdb(payload: Any) -> dict[str, Any] | None:
    """Title, brand, model, image and recorded offers from a UPCitemdb lookup (None when unknown)."""
    if not isinstance(payload, Mapping) or payload.get("code") != "OK":
        return None
    items = payload.get("items")
    if not isinstance(items, list) or not items or not isinstance(items[0], Mapping):
        return None
    item = items[0]
    title = _clean_text(item.get("title"), 200)
    if not title:
        return None
    offers: dict[str, dict[str, Any]] = {}
    for offer in item.get("offers") or []:
        if not isinstance(offer, Mapping):
            continue
        price = parse_price(offer.get("price"))
        link = str(offer.get("link") or "")
        merchant = _clean_text(offer.get("merchant"), 80)
        if price is None or not merchant or not link.lower().startswith("https://"):
            continue
        try:
            check_url(link)
        except UnsafeUrl:
            continue
        updated = offer.get("updated_t")
        entry = {
            "merchant": merchant,
            "domain": _clean_text(offer.get("domain"), 120),
            "price": price,
            "list_price": parse_price(offer.get("list_price")),
            "currency": _clean_text(offer.get("currency"), 8),
            "availability": _clean_text(offer.get("availability"), 40),
            "in_stock": normalize_availability(offer.get("availability")),
            "condition": _clean_text(offer.get("condition"), 40),
            "link": link[:MAX_URL_LENGTH],
            "updated_at": _iso(datetime.fromtimestamp(float(updated), UTC)) if isinstance(updated, (int, float)) and updated > 0 else None,
        }
        key = merchant.lower()
        if key not in offers or price < offers[key]["price"]:
            offers[key] = entry
    images = [str(u) for u in item.get("images") or [] if isinstance(u, str) and u.lower().startswith("https://")]
    return {
        "title": title,
        "brand": _clean_text(item.get("brand"), 120),
        "model": _clean_text(item.get("model"), 120),
        "description": _clean_text(item.get("description"), 600),
        "category": _clean_text(item.get("category"), 200),
        "image": images[0][:MAX_URL_LENGTH] if images else None,
        "lowest_recorded_price": parse_price(item.get("lowest_recorded_price")),
        "highest_recorded_price": parse_price(item.get("highest_recorded_price")),
        "offers": sorted(offers.values(), key=lambda o: o["price"])[:20],
        "source": "UPCitemdb",
    }


class ProductLookup:
    """UPCitemdb lookups with a cache (the free tier allows about 100 a day)."""

    FOUND_SECONDS = 24 * 3600
    MISSING_SECONDS = 6 * 3600
    CACHE_ENTRIES = 300

    def __init__(self, fetcher: GuardedFetcher, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._fetcher = fetcher
        self._monotonic = monotonic
        self._cache: OrderedDict[str, tuple[dict[str, Any] | None, float]] = OrderedDict()

    async def lookup(self, code: str) -> dict[str, Any] | None:
        try:
            gtin = lookup_gtin(normalize_barcode(code)[0])
        except BarcodeError:
            return None
        if gtin is None:
            return None
        cached = self._cache.get(gtin)
        if cached is not None and self._monotonic() - cached[1] < (self.FOUND_SECONDS if cached[0] else self.MISSING_SECONDS):
            self._cache.move_to_end(gtin)
            return cached[0]
        query = display_barcode(gtin)
        try:
            payload = await self._fetcher.get_json(UPCITEMDB_URL + "?" + urlencode({"upc": query}))
        except FetchError as err:
            if err.status == 429:
                raise LookupLimit("The free UPC lookup allowance is used up for today", status=429) from err
            if err.status in (400, 404):
                payload = None
            else:
                raise
        product = parse_upcitemdb(payload)
        self._cache[gtin] = (product, self._monotonic())
        while len(self._cache) > self.CACHE_ENTRIES:
            self._cache.popitem(last=False)
        return product
