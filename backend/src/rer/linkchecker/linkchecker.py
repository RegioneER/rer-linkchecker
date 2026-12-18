from AccessControl import ClassSecurityInfo
from AccessControl.PermissionRole import rolesForPermissionOn
from Acquisition import aq_base
from BTrees.OOBTree import OOBTree
from concurrent.futures import as_completed
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from fnmatch import fnmatchcase
from http.client import responses
from OFS.SimpleItem import SimpleItem
from plone import api
from plone.dexterity.utils import iterSchemata
from plone.dexterity.utils import iterSchemataForType
from plone.restapi.serializer.utils import RESOLVEUID_RE
from Products.CMFCore.interfaces import IContentish
from Products.CMFCore.utils import UniqueObject
from requests.adapters import HTTPAdapter
from rer.linkchecker import _
from urllib.parse import urlparse
from urllib3.exceptions import InsecureRequestWarning
from zExceptions import NotFound
from zope.i18n import translate
from zope.i18nmessageid import Message
from zope.interface import implementer
from zope.interface import Interface
from zope.interface.interfaces import ComponentLookupError
from zope.schema import getFieldsInOrder

import logging
import os
import re
import requests
import threading
import transaction
import urllib3


logger = logging.getLogger(__name__)

# _fetch_status never verifies certificates (see its docstring): silence the
# warning urllib3 would otherwise emit for every single link it checks
urllib3.disable_warnings(InsecureRequestWarning)


class ILinkCheckerTool(Interface):
    """Link checker tool"""

    def clear():
        """Clear the status"""

    def check_site(
        ttl=3600 * 6,
        timeout=15,
        max_workers=10,
        connect_timeout=5,
        host_max_failures=3,
    ):
        """Check the site for links"""

    def check_content(content, ttl=3600 * 6, timeout=15, connect_timeout=5):
        """Check the content for links"""


# the path stops at < and > too: a url that is also the text of its own link
# (<a href="https://a.it">https://a.it</a>) is followed by the closing tag
# with no space in between. Not at ', which real urls do contain (Italian
# Wikipedia titles, text fragments like "all'ambulatorio").
URL_REGEX = re.compile(
    r"((?:(?:https?://)(?:(?:www\.)?(?:[\da-z\.-]+)\.(?:[a-z]{2,6}))(?::[0-9]{1,4})?)(?:[^\"\s\\<>]*)?)"
)
RESOLVEUID_REGEX = re.compile(r"(resolve[Uu]id/[a-zA-Z0-9\-]+)")
# what running text puts right after a url ("see https://a.it.", "(https://a.it),"):
# never the last character of a real url, so it is stripped off the matches
TRAILING_PUNCTUATION = ".,;:!?'"


def _strip_trailing_punctuation(url):
    """Strip the punctuation of the surrounding text off the end of a url.

    A closing parenthesis goes only when unbalanced: "(see https://a.it)"
    loses it, https://it.wikipedia.org/wiki/Foo_(bar) keeps it.
    """
    while url and (
        url[-1] in TRAILING_PUNCTUATION
        or (url[-1] == ")" and url.count(")") > url.count("("))
    ):
        url = url[:-1]
    return url


def extract_links(text):
    """The links (absolute urls and resolveuid paths) found in a text"""
    links = {_strip_trailing_punctuation(url) for url in URL_REGEX.findall(text)}
    links.update(RESOLVEUID_REGEX.findall(text))
    return links


# what a block takes from the copy of a picked content: its @id is the link,
# and a Link content may be rendered as its remote url, for anonymous users
SNAPSHOT_LINK_KEYS = ("@id", "remoteUrl", "getRemoteUrl")


def strip_snapshot_metadata(value):
    """``value`` with only the links of the contents picked in a block.

    The object browser saves a copy of the catalog metadata of the content an
    editor picks (a teaser's href, its moreHref, ...): its ``parent``, its
    ``getURL``, the ``download`` urls of its image scales, ... Only ``@id`` is
    converted to a resolveuid when the page is saved; the rest stay absolute
    urls of whatever host the editor was working on (the editorial backend,
    an internal one like vm71lnx:8300). No block renders them, so they are no
    links of the page: scanned, they were reported as ones no editor could
    find. Of such a copy only the keys in SNAPSHOT_LINK_KEYS are kept.
    """
    if isinstance(value, list):
        return [strip_snapshot_metadata(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "@id" in value and isinstance(value.get("parent"), dict):
        return {key: value[key] for key in SNAPSHOT_LINK_KEYS if key in value}
    return {key: strip_snapshot_metadata(item) for key, item in value.items()}


def links_by_block(value, block_type=None):
    """Yield (link, block_type) for every link in a json-like value.

    block_type is the @type of the innermost block the link sits in: a block
    is a value of a "blocks" mapping, wherever that mapping is (the blocks
    field, a container block such as a grid, a blocksfield). Other @types,
    e.g. the "Document" of a picked content, are not blocks. None outside any
    block.

    Each string is scanned on its own, rather than the json of the whole
    value: a link in it is the same, and json would have escaped any
    non-ascii character, cutting e.g. a link to wiki/Città at "Citt".
    """
    if isinstance(value, str):
        for link in extract_links(value):
            yield link, block_type
    elif isinstance(value, list):
        for item in value:
            yield from links_by_block(item, block_type)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key == "blocks" and isinstance(item, dict):
                for block in item.values():
                    inner = block.get("@type") if isinstance(block, dict) else None
                    yield from links_by_block(block, inner or block_type)
            else:
                yield from links_by_block(item, block_type)


DEFAULT_TTL = 3600 * 6
# generous timeout: some (slow) PA servers answer in ~4-6s even unloaded, and
# under concurrency they cross a tighter timeout and produce false -1 results
DEFAULT_TIMEOUT = 15
# time allowed to open the connection, apart from the time allowed to answer:
# a host that does not even accept the connection is gone, and waiting the
# whole read timeout to find it out is what made dead hosts so expensive
DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_WORKERS = 10
# how often (in handled items) to release memory / create a savepoint
CACHE_GC_EVERY = 500
# max simultaneous requests to the same host (avoid hammering / rate limiting)
DEFAULT_MAX_PER_HOST = 2
# consecutive connection errors after which a host is given up on for the rest
# of the run (0 disables it): the requests run at most DEFAULT_MAX_PER_HOST at
# a time, so a dead host with 70 links would otherwise keep two workers busy
# for 70 connect timeouts
DEFAULT_HOST_MAX_FAILURES = 3
# comma separated domains links must never point to (e.g. the editorial
# backend of the sites): their links are reported without being fetched. A
# domain covers its subdomains too; one with a * is a pattern instead, e.g.
# *-iam.regione.emilia-romagna.it for the editorial domains of every site.
BLACKLIST_ENV = "RER_LINKCHECKER_BLACKLIST_DOMAINS"
# statuses returned by bot-protection: the link usually works for a human but
# cannot be verified automatically (429 Too Many Requests, 403 Forbidden and
# LinkedIn's non-standard 999). Reported apart, not counted as broken.
BLOCKED_STATUSES = {403, 429, 999}
# fake statuses for links without a real http response. Negative so they can
# never collide with a real http status (e.g. LinkedIn really returns 999).
# the request timed out: the server is there but too slow (often recoverable
# by raising the timeout)
STATUS_TIMEOUT = -1
# the http:// link is broken but works over https://: update it in the content
STATUS_HTTPS_ONLY = -2
# connection error: host unreachable, DNS failure, connection refused/reset...
STATUS_CONNECTION_ERROR = -3
# the domain is blacklisted (see BLACKLIST_ENV): the link is wrong wherever it
# points, and is not even fetched
STATUS_BLACKLISTED = -4
# the internal link points to a content that exists, but that visitors cannot
# see (private, or anyway not viewable by anonymous): it works for the editor
# who tries it logged in, and sends a visitor to the login form. Reported only
# on pages visitors can see themselves (see get_broken_links): a draft linking
# to another draft is how work in progress looks, not a problem.
STATUS_NOT_PUBLIC = -5
# what a host is given up on for (see DEFAULT_HOST_MAX_FAILURES). Not a
# timeout: the server did accept the connection, and a slow page tells
# nothing about the next one. On ambiente, applicazioni.regione… answered 200,
# 502 or a timeout depending on the page: given up on after three slow pages
# in a row, it had 28 working links reported as timeouts.
HOST_FAILURE_STATUSES = {STATUS_CONNECTION_ERROR}

# translatable descriptions of the statuses a report usually shows. Explicit
# msgids rather than the english text: 403 and 429 are both "blocked" in
# english but get different translations, and rewording a default must not
# drop its translations
STATUS_DESCRIPTIONS = {
    400: _("status_400", default="Bad request"),
    401: _("status_401", default="Unauthorized"),
    403: _("status_403", default="Request blocked (forbidden)"),
    404: _("status_404", default="Not Found"),
    405: _("status_405", default="Check method not allowed"),
    410: _("status_410", default="Gone"),
    429: _("status_429", default="Check blocked: too many requests"),
    500: _("status_500", default="Internal server error on the target server"),
    503: _("status_503", default="Service temporarily unavailable"),
    521: _("status_521", default="Target server is down"),
    526: _("status_526", default="Invalid SSL certificate"),
    STATUS_TIMEOUT: _(
        "status_timeout",
        default="Timeout (server too slow; try raising the timeout)",
    ),
    STATUS_HTTPS_ONLY: _(
        "status_https_only",
        default="Broken over http but works over https: update the link",
    ),
    STATUS_CONNECTION_ERROR: _(
        "status_connection_error",
        default="Connection error (host unreachable, DNS failure, ...)",
    ),
    STATUS_BLACKLISTED: _(
        "status_blacklisted",
        default="Link to the editorial backend, which requires authentication: "
        "visitors cannot open it. Replace it with an internal link or with the "
        "public address",
    ),
    STATUS_NOT_PUBLIC: _(
        "status_not_public",
        default="Content not visible to visitors (e.g. private): publish it "
        "or remove the link",
    ),
}
# any other bot-protection status (e.g. LinkedIn's 999)
STATUS_BLOCKED = _(
    "status_blocked",
    default="Blocked by bot protection (works for a human, not verifiable)",
)

# what an editor has to do about a link: the same split the panel filters by
# (utils/outcomes.ts in the frontend), keep the two in step. "check" is a
# remainder, not a list, so an outcome nobody classified still lands somewhere
ACTION_FIX = "fix"
ACTION_UPDATE = "update"
ACTION_CHECK = "check"
# gone, or never to be linked: the link has to be removed or replaced
FIX_STATUSES = {404, 410, STATUS_BLACKLISTED}
# reachable over https, so only the url is out of date
UPDATE_STATUSES = {STATUS_HTTPS_ONLY}

# the csv speaks the words of the panel, so whoever downloads what they are
# looking at finds the same columns and labels
CSV_HEADER = [
    _("column_page", default="Site content"),
    _("column_review_state", default="Content state"),
    _("column_link", default="Link to check"),
    _("column_link_type", default="Link type"),
    _("column_location", default="Where the link is"),
    _("column_status", default="Outcome"),
    _("column_status_description", default="Outcome description"),
    _("column_action", default="Link actions"),
]
LINK_TYPE_LABELS = {
    "INTERNAL": _("link_type_internal", default="Internal"),
    "EXTERNAL": _("link_type_external", default="External"),
}
ACTION_LABELS = {
    ACTION_FIX: _("action_fix", default="To fix"),
    ACTION_UPDATE: _("action_update", default="To update"),
    ACTION_CHECK: _("action_check", default="To check"),
}
# where a link is, for the csv: the block types are their ids, the titles an
# editor sees being Volto's, which the backend does not know (the panel shows
# those)
LOCATION_BLOCK = _("location_block", default='block "${block_type}"')
# the blocks field has no title worth showing ("Blocks", untranslated): the
# blocks of the page are just "block x"; any other field holding blocks (a
# blocksfield) is named, "Header: block x"
BLOCKS_FIELD = "blocks"


def format_duration(seconds):
    """A duration in seconds, spelled out for a human reading a log.

    Sub-minute runs keep a decimal, since that is where the interesting
    difference is; longer ones are split into hours and minutes, because
    "took 4325.87 seconds" makes the reader do the division. The stored value
    keeps its full precision: this is only how it is printed.
    """
    if seconds is None:
        return "unknown"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    return f"{minutes}m {secs}s"


def log_progress(items, label, total, unit="items"):
    """Yield from ``items``, logging progress every 5%.

    ``total`` is passed in rather than measured: the interesting iterables
    here are generators (as_completed, a set being consumed) whose length is
    not known from the outside.
    """
    total = max(total, 1)
    next_update = 5
    for i, item in enumerate(items, start=1):
        percentage = min((i * 100) // total, 100)
        if percentage >= next_update:
            logger.info("### %s %d%% (%d/%d %s) ###", label, percentage, i, total, unit)
            next_update += 5
        yield item


def blacklisted_domains():
    """The domains of BLACKLIST_ENV, lowercased.

    Read on every call rather than once at import: the variable belongs to the
    deployment, and the tests set it per case.
    """
    value = os.environ.get(BLACKLIST_ENV, "")
    return tuple(
        domain.strip().lower() for domain in value.split(",") if domain.strip()
    )


def is_blacklisted(link, domains):
    """Whether the host of ``link`` matches one of ``domains``.

    A plain domain matches itself and its subdomains, but not a host that
    merely ends with the same letters: "notapplicazioni.regione…" is not
    "applicazioni.regione…". A domain with a * is matched as a pattern over
    the whole host, where * stands for any characters, dots included:
    "*-iam.regione…" matches "ambiente-iam.regione…", not "iam.regione…".
    """
    if not domains:
        return False
    try:
        host = (urlparse(link).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    return any(
        fnmatchcase(host, domain)
        if "*" in domain
        else host == domain or host.endswith("." + domain)
        for domain in domains
    )


class HostBreaker:
    """Give up on a host after ``max_failures`` consecutive failures.

    A failure is a connection error (HOST_FAILURE_STATUSES); any other
    outcome, an http error or a timeout included, proves the host accepts
    connections and resets the count. Once given up on, the links of the host
    not yet checked get the status of the failure that tripped it, without
    being fetched.

    Shared by the worker threads, hence the lock. ``max_failures <= 0``
    disables it.
    """

    def __init__(self, max_failures=DEFAULT_HOST_MAX_FAILURES):
        self.max_failures = max_failures
        self._lock = threading.Lock()
        self._failures = {}
        # host -> the status it was given up on for
        self.given_up = {}
        # the links answered by the breaker instead of the network
        self.skipped = set()

    def skip(self, host, link):
        """The status to report for ``link`` without fetching it, if its host
        was given up on; None if it has to be fetched."""
        with self._lock:
            status = self.given_up.get(host)
            if status is not None:
                self.skipped.add(link)
            return status

    def record(self, host, status):
        """Account for the outcome of a request to ``host``."""
        if self.max_failures <= 0:
            return
        with self._lock:
            if status not in HOST_FAILURE_STATUSES:
                self._failures[host] = 0
                return
            self._failures[host] = self._failures.get(host, 0) + 1
            if self._failures[host] >= self.max_failures:
                self.given_up.setdefault(host, status)


@implementer(ILinkCheckerTool)
class LinkCheckerTool(UniqueObject, SimpleItem):
    """Tool to check links in the site"""

    id = "portal_linkchecker"
    meta_type = "Link Checker Tool"
    security = ClassSecurityInfo()

    def __init__(self):
        # link -> (last_update, status_code)
        self._external_links_status = OOBTree()
        # last update
        self._last_update = None
        # duration (in seconds) of the last full site check
        self._last_duration = None
        # UUID -> (last_update, [(link1, status1, where1), ...], page)
        # where page describes the content as it was at check time (see
        # _page_info), and where is a tuple of (field, block_type), the places
        # of the content the link is in (see _find_link_locations). Results
        # stored before page existed have two items, links stored before
        # where existed are (link, status) pairs.
        self._outgoing_links = OOBTree()

    @property
    def user_agent(self):
        return (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36"
        )

    @property
    def request_headers(self):
        """Headers sent when checking an external link.

        Accept is here because requests defaults it to ``*/*``, and some servers
        negotiate on it and answer 404 to a request that does not declare it
        accepts html, which would show up as a broken link. It keeps the
        ``*/*;q=0.8`` fallback a browser sends, so links to pdf or images are
        not rejected either.
        Sec-Fetch-Mode is here because claiming to be a browser through the user
        agent without the metadata a real navigation carries is enough for some
        servers to reject the request: facebook.com answers 400 to it, while it
        serves both a full browser and an honestly non-browser client.
        """
        return {
            "User-Agent": self.user_agent,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            ),
            "Sec-Fetch-Mode": "navigate",
        }

    @property
    def portal_url(self):
        url = getattr(self, "_v_portal_url", None)
        if url is None:
            url = api.portal.get().absolute_url()
            self._v_portal_url = url
        return url

    def clear(self):
        """Clear the status"""
        self._external_links_status.clear()
        self._outgoing_links.clear()
        self._last_update = None
        self._last_duration = None

    def check_site(
        self,
        ttl=DEFAULT_TTL,
        timeout=DEFAULT_TIMEOUT,
        max_workers=DEFAULT_WORKERS,
        connect_timeout=DEFAULT_CONNECT_TIMEOUT,
        host_max_failures=DEFAULT_HOST_MAX_FAILURES,
    ):
        """Check the site for links

        :param ttl: the time to live for the external links status
        :param timeout: per-request (read) timeout (seconds) for external links
        :param max_workers: number of concurrent threads checking external links
        :param connect_timeout: time (seconds) allowed to open a connection
        :param host_max_failures: consecutive connection errors after which a
            host is given up on for the run (0: never)
        """
        start = datetime.now()
        logger.info("# Start checking site for links #")
        portal = api.portal.get()
        outgoing, pages = self._crawl_outgoing_links(portal)
        statuses = self._check_links(
            outgoing,
            ttl=ttl,
            timeout=timeout,
            max_workers=max_workers,
            connect_timeout=connect_timeout,
            host_max_failures=host_max_failures,
        )
        self._store_results(outgoing, statuses, pages)

        self._last_update = datetime.now()
        self._last_duration = (self._last_update - start).total_seconds()
        logger.info(
            "# End checking site for links: took %s #",
            format_duration(self._last_duration),
        )

    def _crawl_outgoing_links(self, portal):
        """Phase 1: collect the outgoing links of every content (no network),
        and what the report shows about the content (see _page_info).

        :return: (dict content UID -> dict link -> where, dict content UID ->
            page), where being the places of the content the link is in
        """
        catalog = api.portal.get_tool("portal_catalog")
        portal_path = "/".join(portal.getPhysicalPath())
        brains = catalog.unrestrictedSearchResults(path=portal_path)
        outgoing = {}
        pages = {}
        for i, brain in enumerate(log_progress(brains, "CRAWL", len(brains)), start=1):
            try:
                obj = brain._unrestrictedGetObject()
            except (AttributeError, KeyError, NotFound):
                logger.warning("[Skipping] stale catalog entry %s", brain.getPath())
                continue
            logger.debug("[Crawling] %s", brain.getPath())
            uid = obj.UID()
            outgoing[uid] = self._find_link_locations(obj)
            pages[uid] = self._page_info_from_brain(brain, portal_path)
            if i % CACHE_GC_EVERY == 0:
                # keep the ZODB pickle cache under control on big sites
                portal._p_jar.cacheGC()

        # the site root (homepage blocks) may not be in the catalog
        try:
            portal_uid = portal.UID()
        except AttributeError:
            portal_uid = None
        if portal_uid and portal_uid not in outgoing:
            outgoing[portal_uid] = self._find_link_locations(portal)
            pages[portal_uid] = self._page_info(portal)
        return outgoing, pages

    def _check_links(
        self,
        outgoing,
        ttl=DEFAULT_TTL,
        timeout=DEFAULT_TIMEOUT,
        max_workers=DEFAULT_WORKERS,
        connect_timeout=DEFAULT_CONNECT_TIMEOUT,
        host_max_failures=DEFAULT_HOST_MAX_FAILURES,
    ):
        """Phase 2: check every *unique* link the crawl found.

        A link shared by ten pages is checked once; external links go through
        the concurrent checker, internal ones resolve against the ZODB and are
        therefore done in this thread. Links to a blacklisted domain are
        neither: they are answered STATUS_BLACKLISTED on the spot, even when
        the domain is the one the check runs on (portal_url), since the
        blacklist names the domains contents must never point to.

        :return: dict link -> status, covering every link in ``outgoing``
        """
        domains = blacklisted_domains()
        internal_links = set()
        external_links = set()
        blacklisted_links = set()
        for links in outgoing.values():
            for link in links:
                if is_blacklisted(link, domains):
                    blacklisted_links.add(link)
                elif self._is_internal(link):
                    internal_links.add(link)
                else:
                    external_links.add(link)

        logger.info(
            "# Checking %d unique external and %d unique internal links "
            "(%d more to a blacklisted domain, not checked) #",
            len(external_links),
            len(internal_links),
            len(blacklisted_links),
        )
        statuses = self._check_external_links(
            external_links,
            ttl=ttl,
            timeout=timeout,
            max_workers=max_workers,
            connect_timeout=connect_timeout,
            host_max_failures=host_max_failures,
        )
        # not cached: the status is the blacklist's, which may change any time
        statuses.update(dict.fromkeys(blacklisted_links, STATUS_BLACKLISTED))
        for link in log_progress(
            internal_links, "INTERNAL LINKS", len(internal_links), unit="links"
        ):
            statuses[link] = self._check_internal_link(link)
        return statuses

    def _store_results(self, outgoing, statuses, pages):
        """Phase 3: store the per-content results, dropping the stale ones."""
        now = datetime.now()
        for count, (uuid, links) in enumerate(outgoing.items(), start=1):
            self._outgoing_links[uuid] = (
                now,
                [(link, statuses[link], where) for link, where in links.items()],
                pages[uuid],
            )
            if count % CACHE_GC_EVERY == 0:
                transaction.savepoint(optimistic=True)

        # drop results of contents that no longer exist (deleted since the last
        # run), so the stored data mirrors the current site
        stale = [uuid for uuid in self._outgoing_links if uuid not in outgoing]
        for uuid in stale:
            del self._outgoing_links[uuid]
        if stale:
            logger.info("# Removed %d stale content(s) from results #", len(stale))

    def check_content(
        self,
        content,
        ttl=DEFAULT_TTL,
        timeout=DEFAULT_TIMEOUT,
        connect_timeout=DEFAULT_CONNECT_TIMEOUT,
    ):
        """Check the content for links

        One content, one link after the other: no HostBreaker here, there are
        too few links to the same host for it to pay off.

        :param content: the content to check
        :param ttl: the time to live for the external links status
        :param timeout: per-request (read) timeout (seconds) for external links
        :param connect_timeout: time (seconds) allowed to open a connection
        """
        uuid = content.UID()
        domains = blacklisted_domains()
        results = []
        for link, where in self._find_link_locations(content).items():
            if is_blacklisted(link, domains):
                status = STATUS_BLACKLISTED
            elif self._is_internal(link):
                status = self._check_internal_link(link)
            else:
                status = self._check_external_link(
                    link, ttl=ttl, timeout=timeout, connect_timeout=connect_timeout
                )
            results.append((link, status, where))
        self._outgoing_links[uuid] = (datetime.now(), results, self._page_info(content))

    @staticmethod
    def _is_ok(status):
        """A link is valid on any 2xx status: e.g. EUR-Lex answers
        202 Accepted for perfectly working documents."""
        return 200 <= status < 300

    @staticmethod
    def _is_blocked(status):
        """Bot-protection response: the link usually works for a human but
        cannot be verified automatically (e.g. LinkedIn 999, 403, 429)."""
        return status in BLOCKED_STATUSES

    @staticmethod
    def _action(status):
        """What an editor has to do about a link with this status (one of the
        ACTION_* constants)."""
        if status in FIX_STATUSES:
            return ACTION_FIX
        if status in UPDATE_STATUSES:
            return ACTION_UPDATE
        return ACTION_CHECK

    @classmethod
    def _status_description(cls, status, request=None):
        """Human readable description of a link status

        Translated in the language negotiated for request; without one (e.g.
        the check_broken_links script log) it is the english default.
        Statuses with no description of their own fall back to the (english)
        http reason phrase.
        """
        message = STATUS_DESCRIPTIONS.get(status)
        if message is None and cls._is_blocked(status):
            message = STATUS_BLOCKED
        if message is None:
            return responses.get(status, "")
        return translate(message, context=request)

    def get_page_with_broken_links(self):
        """
        :return: iterator with items as
                 (uid, [(link1, status1), link2, status2), ...])

        Bot-protected links (see _is_blocked) and links to contents visitors
        cannot see (STATUS_NOT_PUBLIC) are not reported as broken: both work,
        the first for a human, the second for whoever may see the content.
        Contents deleted since the last check are skipped.
        """
        candidates = []
        for uid, _last_update, links, _page in self._stored_results():
            broken_links = [
                item
                for item in links
                if not self._is_ok(item[1])
                and not self._is_blocked(item[1])
                and item[1] != STATUS_NOT_PUBLIC
            ]
            if broken_links:
                candidates.append((uid, broken_links))
        existing = self._existing_contents(uid for uid, _links in candidates)
        for uid, broken_links in candidates:
            if uid in existing:
                yield (uid, broken_links)

    def get_broken_links(self, request=None):
        """Iterate the stored report, one dict per broken link.

        :param request: translate status_description and review_state_title
            in its language

        This is the flat view of the results and the single source every report
        is built from. Unlike get_page_with_broken_links, bot-protected links
        are included: they carry their own description, so a reader can tell
        "could not be verified" apart from "broken" and filter on it.

        Everything is as it was at check time, the page included: its title,
        type, workflow state and visibility, so the whole report holds at the
        time it says it was generated. A page moved since is still found from
        the stored path, through the redirect Plone keeps. Only two things are
        read now: the url of the site, from the request, since the check runs
        out of band, with no request to build a public url from; and whether
        the page still exists, so contents deleted since the last check are
        skipped. Both cost one catalog query for the whole report.

        Links to non-public contents (STATUS_NOT_PUBLIC) found on a page
        visitors cannot see either are left out: both pages are read by
        editors only.

        Deliberately unfiltered: a caller that needs both the whole set (to
        count) and a subset (to display) walks once and filters with
        filter_links.

        The page an item belongs to is described with the plone.restapi field
        names (@id, @type, title, UID), so a client can treat it as any other
        content reference. The link's own fields are named apart from those:
        link_type, not type, and status_description, not description.

        action (one of the ACTION_* constants) says what an editor has to do
        about the link, so a client never has to repeat the status -> action
        mapping, nor its "everything else is check" remainder.

        review_state is the workflow state of the page, and review_state_title
        its title in the language of the request. Both are None for a content
        without a workflow.

        locations says where in the page the link is: one dict per place,
        with the field (its id and its title in the language of the request)
        and the @type of the block holding it, None outside blocks. Empty for
        the results stored before it was, until the next check.
        """
        candidates = []
        for uid, last_update, links, page in self._stored_results():
            broken = [item for item in links if not self._is_ok(item[1])]
            if broken:
                candidates.append((uid, last_update, broken, page))
        if not candidates:
            return
        portal = api.portal.get()
        portal_path = "/".join(portal.getPhysicalPath())
        portal_url = portal.absolute_url()
        existing = self._existing_contents(uid for uid, *_rest in candidates)
        # one title per state and type, rather than one workflow lookup and
        # one translation per row
        state_titles = {}
        # one title per type and field, rather than one schema walk per row
        field_titles = {}
        for uid, last_update, broken, page in candidates:
            if uid not in existing:
                # content deleted after the last check
                continue
            if page is None:
                # stored before the page was: described as it is now, until
                # the next check stores it
                page = self._legacy_page_info(existing[uid], portal, portal_path)
            if not page["public"]:
                broken = [item for item in broken if item[1] != STATUS_NOT_PUBLIC]
            key = (page["review_state"], page["portal_type"])
            if key not in state_titles:
                state_titles[key] = self._review_state_title(*key, request=request)
            page_fields = {
                "@id": portal_url + page["path"],
                "@type": page["portal_type"],
                "title": page["title"],
                "UID": uid,
                "review_state": page["review_state"],
                "review_state_title": state_titles[key],
            }
            for link, status, *where in broken:
                locations = [
                    self._location(
                        page["portal_type"],
                        field,
                        block_type,
                        field_titles,
                        request=request,
                    )
                    for field, block_type in (where[0] if where else ())
                ]
                yield dict(
                    page_fields,
                    **self._link_fields(link, status, request=request),
                    locations=locations,
                    last_update=last_update,
                )

    @staticmethod
    def _location(portal_type, field, block_type, field_titles, request=None):
        """One place of a page a link is in, as a report item lists it.

        :param field_titles: cache (portal_type, field) -> title, shared by
            the whole report
        """
        key = (portal_type, field)
        if key not in field_titles:
            title = None
            try:
                for schemata in iterSchemataForType(portal_type):
                    if field in schemata:
                        title = translate(
                            schemata[field].title, domain="plone", context=request
                        )
                        break
            except ComponentLookupError:
                # a type gone since the check: the id will do
                logger.debug("No schema for %s", portal_type, exc_info=True)
            field_titles[key] = title or field
        return {
            "field": field,
            "field_title": field_titles[key],
            "block_type": block_type,
        }

    @staticmethod
    def _location_label(location, request=None):
        """Where a link is, as one line of text (the csv's)."""
        if location["block_type"] is None:
            return location["field_title"]
        # the mapping goes on the message: translate ignores its own for one
        block = translate(
            Message(LOCATION_BLOCK, mapping={"block_type": location["block_type"]}),
            context=request,
        )
        if location["field"] == BLOCKS_FIELD:
            return block
        return f"{location['field_title']}: {block}"

    def _link_fields(self, link, status, request=None):
        """The fields of a report item about the link itself."""
        return {
            "link": link,
            "link_type": "INTERNAL" if self._is_internal(link) else "EXTERNAL",
            "status": status,
            "status_description": self._status_description(status, request=request),
            "action": self._action(status),
        }

    def _stored_results(self):
        """(uid, last_update, links, page) for every stored content.

        page is None for the results stored before it was (two items instead
        of three), which stay readable until the next check rewrites them.
        """
        for uid, (last_update, links, *page) in self._outgoing_links.items():
            yield uid, last_update, links, (page[0] if page else None)

    @staticmethod
    def _existing_contents(uids):
        """The contents among ``uids`` that still exist, as a dict UID ->
        brain, in one catalog query rather than one per content.

        The site root may be missing from the catalog, and is never deleted:
        it is always there, with None for a brain.
        """
        uids = list(uids)
        if not uids:
            return {}
        catalog = api.portal.get_tool("portal_catalog")
        existing = {
            brain.UID: brain for brain in catalog.unrestrictedSearchResults(UID=uids)
        }
        portal_uid = getattr(api.portal.get(), "UID", lambda: None)()
        if portal_uid in uids:
            existing.setdefault(portal_uid, None)
        return existing

    def _legacy_page_info(self, brain, portal, portal_path):
        """_page_info for results stored without it: from the brain, or from
        the site root, which may have none."""
        if brain is None:
            return self._page_info(portal)
        return self._page_info_from_brain(brain, portal_path)

    def _page_info(self, content):
        """What the report shows about a content, as a plain dict stored with
        its results, so the report reads it rather than the catalog:

        - path: relative to the site, the public url being the site's url
          read when the report is read (the check has no request to build
          it), followed by this path
        - title, portal_type
        - review_state: None without a workflow
        - public: whether visitors (anonymous) can see it, which decides
          whether its links to non-public contents are a problem
        """
        portal = api.portal.get()
        portal_path = "/".join(portal.getPhysicalPath())
        brains = api.content.find(UID=content.UID(), unrestricted=True)
        if brains:
            return self._page_info_from_brain(brains[0], portal_path)
        # the site root may not be in the catalog
        return {
            "path": "/".join(content.getPhysicalPath())[len(portal_path) :],
            "title": content.Title(),
            "portal_type": content.portal_type,
            "review_state": api.content.get_state(obj=content, default=None),
            "public": self._is_public_object(content),
        }

    def _page_info_from_brain(self, brain, portal_path):
        """_page_info out of a catalog brain, without loading the content."""
        return {
            "path": brain.getPath()[len(portal_path) :],
            "title": brain.Title,
            "portal_type": brain.portal_type,
            "review_state": brain.review_state or None,
            "public": self._is_public(brain),
        }

    @staticmethod
    def filter_links(items, status=None, link_type=None, review_state=None):
        """Filter get_broken_links items, the one place filtering happens.

        :param items: iterable of get_broken_links dicts
        :param status: keep only these statuses (iterable of int)
        :param link_type: keep only "INTERNAL" or "EXTERNAL"
        :param review_state: keep only the pages in these workflow states
            (iterable of state ids); a page without a workflow never matches
        """
        wanted = set(status) if status else None
        wanted_states = set(review_state) if review_state else None
        for item in items:
            if wanted is not None and item["status"] not in wanted:
                continue
            if link_type is not None and item["link_type"] != link_type:
                continue
            if wanted_states is not None and item["review_state"] not in wanted_states:
                continue
            yield item

    def get_rows(self, status=None, link_type=None, review_state=None, request=None):
        """The report as csv rows, header included.

        :param request: translate the header, the labels and the descriptions
            in its language; without one they are the english defaults

        The status stays a bare number next to its description, so a
        spreadsheet can sort and filter on it.

        example usage:

            tool = api.portal.get_tool("portal_linkchecker")
            writer = csv.writer(open("broken_links.csv", "w"))
            for row in tool.get_rows():
                writer.writerow(row)
        """
        yield [translate(column, context=request) for column in CSV_HEADER]
        # once per report rather than once per row: every translate negotiates
        # the language again
        link_types = {
            key: translate(label, context=request)
            for key, label in LINK_TYPE_LABELS.items()
        }
        actions = {
            key: translate(label, context=request)
            for key, label in ACTION_LABELS.items()
        }
        items = self.filter_links(
            self.get_broken_links(request=request),
            status=status,
            link_type=link_type,
            review_state=review_state,
        )
        for item in items:
            yield [
                item["@id"],
                item["review_state_title"] or "",
                item["link"],
                link_types[item["link_type"]],
                "; ".join(
                    self._location_label(location, request=request)
                    for location in item["locations"]
                ),
                item["status"],
                item["status_description"],
                actions[item["action"]],
            ]

    def _find_links(self, item):
        """The links in the content, as a list (see _find_link_locations)."""
        return list(self._find_link_locations(item))

    def _find_link_locations(self, item):
        """Find links in the content, and where they are.

        Works on raw field values: blocks and richtext store internal links
        in the resolveuid/<uid> form, which is exactly what we want to check.

        :return: dict link -> tuple of (field, block_type), in the order of
            the fields: the field the link is in, and the @type of the block
            holding it, None for a field without blocks (e.g. description,
            text). An editor told "it is in the description" finds a link
            the page may well not show as one.
        """
        locations = {}
        obj = aq_base(item)
        if not hasattr(obj, "portal_type"):
            return {}
        for schemata in iterSchemata(obj):
            # the field itself is of no use here: values are read off the
            # object, raw, whatever the field type declares
            for name, _field in getFieldsInOrder(schemata):
                if name in ["blocks_layout"]:
                    continue
                value = getattr(obj, name, None)
                if not value:
                    continue
                # plone.app.textfield RichTextValue
                value = getattr(value, "raw", value)
                if isinstance(value, dict):
                    value = strip_snapshot_metadata(value)
                    if name == BLOCKS_FIELD:
                        # the field is the "blocks" mapping itself
                        value = {BLOCKS_FIELD: value}
                elif not isinstance(value, str):
                    continue
                for link, block_type in links_by_block(value):
                    # a dict rather than a set, to keep the order found
                    locations.setdefault(link, {})[(name, block_type)] = None
        return {link: tuple(where) for link, where in locations.items()}

    def _is_internal(self, link):
        """Check if the link is internal"""
        if link.startswith(self.portal_url):
            return True
        # an absolute url to another host is external; anything else is a
        # relative link (resolveuid/<uid>, /a/path), so it is ours
        return not link.startswith(("http://", "https://"))

    def _check_internal_link(self, link):
        """Check the internal link: 404 if its target does not exist,
        STATUS_NOT_PUBLIC if it exists but visitors cannot see it, 200
        otherwise."""
        logger.debug("Checking internal link %s", link)
        link = link.replace(self.portal_url, "")
        # drop query string and fragment before resolving
        link = link.split("#")[0].split("?")[0]
        match = RESOLVEUID_RE.match(link)
        if match is not None:
            uid, _ = match.groups()
            brains = api.content.find(UID=uid, unrestricted=True)
            if not brains:
                return 404
            return 200 if self._is_public(brains[0]) else STATUS_NOT_PUBLIC
        try:
            target = api.content.get(path=link)
        except (NotFound, IndexError):
            return 404
        if not target:
            # TODO: redirection tool
            return 404
        return 200 if self._is_public_object(target) else STATUS_NOT_PUBLIC

    @staticmethod
    def _is_public(brain):
        """Whether visitors (anonymous) can see the content of ``brain``.

        Read off the allowedRolesAndUsers index rather than off the object:
        it holds exactly the roles with the View permission, local roles
        included, and loading thousands of linked contents just to ask them
        would cost the whole ZODB cache.
        """
        catalog = api.portal.get_tool("portal_catalog")
        index = catalog._catalog.getIndex("allowedRolesAndUsers")
        return "Anonymous" in (index.getEntryForObject(brain.getRID(), None) or ())

    @staticmethod
    def _is_public_object(target):
        """Whether visitors (anonymous) can see ``target``, for the links
        written as a path, which resolve to an object rather than a brain.

        Only contents are judged: a path may also lead to a view or a method,
        which carry no permission settings of their own and would always look
        private.
        """
        if not IContentish.providedBy(target):
            return True
        return "Anonymous" in rolesForPermissionOn("View", target)

    @staticmethod
    def _review_state_title(review_state, portal_type, request=None):
        """The title of a workflow state, translated, as Plone shows it."""
        if not review_state:
            return None
        workflow = api.portal.get_tool("portal_workflow")
        title = workflow.getTitleForStateOnType(review_state, portal_type)
        return translate(title, domain="plone", context=request)

    def _check_external_links(
        self,
        links,
        ttl=DEFAULT_TTL,
        timeout=DEFAULT_TIMEOUT,
        max_workers=DEFAULT_WORKERS,
        max_per_host=DEFAULT_MAX_PER_HOST,
        connect_timeout=DEFAULT_CONNECT_TIMEOUT,
        host_max_failures=DEFAULT_HOST_MAX_FAILURES,
    ):
        """Check a set of unique external links, concurrently.

        Requests to the same host are throttled to ``max_per_host`` at a time
        so we don't hammer a single server (which would answer 503 / time out
        and produce false positives); different hosts still run in parallel.
        A host that keeps failing is given up on (see HostBreaker): the links
        it leaves unchecked are reported, but not cached, so the next run
        tries them again.

        :return: dict link -> status
        """
        statuses, to_check = self._split_cached(links, ttl=ttl)
        if not to_check:
            # said out loud: nothing is fetched here, and a log that jumps
            # straight to the internal links looks like the external ones were
            # forgotten rather than answered out of the cache
            logger.info(
                "# Not checking the %d external links: their cached status is "
                "still fresh (ttl %ss, not expired yet). Use ttl=0 to force a "
                "recheck #",
                len(statuses),
                ttl,
            )
            return statuses

        logger.info(
            "# Checking %d external links (%d fresh from cache, ttl %ss) #",
            len(to_check),
            len(statuses),
            ttl,
        )
        # from here to the transaction.begin() below nothing must touch the
        # ZODB, or the connection we just gave back would be re-opened right
        # away: the results are collected in a plain list and written to the
        # cache once the database is back
        reconnect = self._disconnect_db()
        breaker = HostBreaker(host_max_failures)
        fetched = list(
            log_progress(
                self._fetch_statuses(
                    to_check,
                    timeout=timeout,
                    max_workers=max_workers,
                    max_per_host=max_per_host,
                    connect_timeout=connect_timeout,
                    breaker=breaker,
                ),
                "EXTERNAL LINKS",
                len(to_check),
                unit="links",
            )
        )
        if reconnect:
            transaction.begin()

        # one timestamp for the whole batch: it is the time of the run, and
        # the seconds between the first link and the last are of no interest
        # to a ttl measured in hours
        now = datetime.now()
        for link, status in fetched:
            statuses[link] = status
            if link not in breaker.skipped:
                self._external_links_status[link] = (now, status)
        self._log_given_up_hosts(breaker)
        return statuses

    def _log_given_up_hosts(self, breaker):
        """One line per host the breaker gave up on, with what it cost."""
        skipped = {}
        for link in breaker.skipped:
            host = self._host_of(link)
            skipped[host] = skipped.get(host, 0) + 1
        for host, status in sorted(breaker.given_up.items()):
            logger.info(
                "# Host %s given up after %d consecutive failures (%s): "
                "%d links not checked #",
                host,
                breaker.max_failures,
                self._status_description(status),
                skipped.get(host, 0),
            )

    def _disconnect_db(self):
        """Hand the database connection back before the network phase.

        Checking the external links takes minutes, often hours, and never
        touches the database: RelStorage would sit on an open PostgreSQL
        session for the whole time -- idle, and between polls idle *in
        transaction* -- and the server (or a pooler, or a firewall in between)
        closes a session left inactive that long. The next catalog query then
        dies with "server closed the connection unexpectedly", throwing away a
        run that had already done all the expensive work.

        So the transaction is closed and the connection dropped: nothing is
        held while we are on the network, and there is no server-side timeout
        to guess. RelStorage opens a new one by itself at the first use that
        follows, and the caller makes that happen through transaction.begin(),
        i.e. at a transaction boundary, with a clean poll and a fresh
        snapshot -- rather than in the middle of a transaction whose MVCC view
        is older than what a new connection would see.

        Closing the transaction is a formality, since the crawl only reads,
        but it is a commit rather than an abort so that a caller which did
        have pending changes does not silently lose them.

        :return: True if the connection was dropped, in which case the caller
                 must begin a new transaction before touching the ZODB again.
        """
        storage = getattr(self._p_jar, "_storage", None)
        if getattr(storage, "_load_connection", None) is None:
            # not RelStorage: a FileStorage (or the DemoStorage the tests run
            # on) is a local file, there is no connection to give back and no
            # server that could close it under us
            return False

        transaction.commit()
        self._drop_db_connections(storage)
        return True

    @staticmethod
    def _drop_db_connections(storage):
        """Close the database connections RelStorage is holding open.

        Best effort: not managing to give a connection back is no reason to
        lose the run, it only leaves us with the problem we had before.
        """
        try:
            storage._load_connection.drop()
            # the pool only ever holds connections nobody is using, and they
            # would go stale just the same
            store_connection_pool = getattr(storage, "_store_connection_pool", None)
            if store_connection_pool is not None:
                store_connection_pool.drop_all()
        except Exception:
            logger.exception("Could not drop the database connection(s)")

    def _split_cached(self, links, ttl=DEFAULT_TTL):
        """Tell the links whose cached status is still fresh from the rest.

        :return: (dict link -> cached status, list of links left to check)
        """
        now = datetime.now()
        statuses = {}
        to_check = []
        for link in links:
            cached = self._external_links_status.get(link)
            if cached and (now - cached[0]).total_seconds() < ttl:
                statuses[link] = cached[1]
            else:
                to_check.append(link)
        return statuses, to_check

    def _fetch_statuses(
        self,
        to_check,
        timeout=DEFAULT_TIMEOUT,
        max_workers=DEFAULT_WORKERS,
        max_per_host=DEFAULT_MAX_PER_HOST,
        connect_timeout=DEFAULT_CONNECT_TIMEOUT,
        breaker=None,
    ):
        """Yield (link, status) for each link in ``to_check``, over the network.

        Or not over the network, for the links of a host ``breaker`` gave up
        on: it answers for them, and keeps track of which ones it answered.
        With ``max_workers <= 1`` the checks run inline in the current thread
        (no ThreadPoolExecutor): handy to drop a pdb breakpoint, since a
        debugger cannot attach to worker threads. Nothing here touches the
        ZODB: partly because it runs in threads, and partly because while this
        runs there is no database connection to touch (see _disconnect_db).
        """
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=max_workers, pool_maxsize=max_workers)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        headers = self.request_headers
        # one semaphore per host, built upfront to avoid races between threads
        semaphores = {
            host: threading.Semaphore(max_per_host)
            for host in {self._host_of(link) for link in to_check}
        }

        if breaker is None:
            breaker = HostBreaker(max_failures=0)

        def worker(link):
            host = self._host_of(link)
            with semaphores[host]:
                # asked once the semaphore is ours: the links queued behind
                # the requests that gave the host up must not start either
                status = breaker.skip(host, link)
                if status is not None:
                    logger.debug("Skipped external link %s -> %s", link, status)
                    return status
                logger.debug("Checking external link %s", link)
                status = self._fetch_status(
                    link,
                    timeout=timeout,
                    headers=headers,
                    session=session,
                    connect_timeout=connect_timeout,
                )
                breaker.record(host, status)
                logger.debug("Checked external link %s -> %s", link, status)
                return status

        if max_workers <= 1:
            for link in to_check:
                yield link, worker(link)
            return
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(worker, link): link for link in to_check}
            for future in as_completed(futures):
                yield futures[future], future.result()

    @staticmethod
    def _host_of(link):
        """Lowercased host of a link, used to group/throttle requests"""
        try:
            return urlparse(link).netloc.lower()
        except ValueError:
            return ""

    def _check_external_link(
        self,
        link,
        ttl=DEFAULT_TTL,
        timeout=DEFAULT_TIMEOUT,
        connect_timeout=DEFAULT_CONNECT_TIMEOUT,
    ):
        """Check a single external link, honoring the cached status"""
        logger.debug("Checking external link %s", link)
        cached = self._external_links_status.get(link)
        if cached:
            last_update, status = cached
            if (datetime.now() - last_update).total_seconds() < ttl:
                return status
        headers = self.request_headers
        status = self._fetch_status(
            link, timeout=timeout, headers=headers, connect_timeout=connect_timeout
        )
        self._external_links_status[link] = (datetime.now(), status)
        return status

    @staticmethod
    def _fetch_status(
        link, timeout, headers, session=None, connect_timeout=DEFAULT_CONNECT_TIMEOUT
    ):
        """Fetch the status of an external link.

        ``timeout`` is the time allowed to answer, ``connect_timeout`` the time
        allowed to open the connection, never longer than ``timeout``: whoever
        asks for 3 seconds does not expect to wait 5 for a dead host. A host
        that does not accept the connection in time is a connection error,
        not a timeout: raising the timeout, which is what STATUS_TIMEOUT
        suggests, would not bring it back.

        HEAD avoids downloading the body; some servers mishandle HEAD, so
        statuses >= 400 are double-checked with a streaming GET.
        No retries: a transient failure (timeout, 429, 503) is reported as-is.
        It may be a false positive, but retrying every failing link would slow
        a full-site check down too much.
        A broken http:// link that works over https is reported as
        STATUS_HTTPS_ONLY: browsers silently upgrade to https, so the link
        appears to work but should be updated in the content.
        Certificates are never verified (verify=False): we only care whether
        the resource is reachable, and plenty of otherwise working servers omit
        their intermediate certificate, which browsers fetch themselves but
        requests/certifi does not, so verifying would report them as broken.
        Called from worker threads: must not touch the ZODB.
        """
        if session is None:
            session = requests.Session()
        timeouts = (min(connect_timeout, timeout), timeout)

        def fetch(url):
            try:
                res = session.head(
                    url,
                    headers=headers,
                    timeout=timeouts,
                    allow_redirects=True,
                    verify=False,
                )
                status = res.status_code
                if status >= 400:
                    res = session.get(
                        url,
                        headers=headers,
                        timeout=timeouts,
                        stream=True,
                        verify=False,
                    )
                    status = res.status_code
                    res.close()
                return status
            except requests.exceptions.ConnectTimeout:
                # before Timeout, which it subclasses
                return STATUS_CONNECTION_ERROR
            except requests.exceptions.Timeout:
                return STATUS_TIMEOUT
            except requests.exceptions.RequestException:
                return STATUS_CONNECTION_ERROR
            except (urllib3.exceptions.HTTPError, ValueError):
                # requests does not wrap everything urllib3 raises: a host
                # with a label longer than 63 chars (e.g. a link glued to the
                # following markup, "https://foo.it%3cbr...") fails only when
                # connecting, with a bare LocationParseError. A malformed url
                # cannot be reached: report it instead of killing the run.
                return STATUS_CONNECTION_ERROR

        status = fetch(link)
        if not LinkCheckerTool._is_ok(status) and link.startswith("http://"):
            https_link = link.replace("http://", "https://", 1)
            if LinkCheckerTool._is_ok(fetch(https_link)):
                return STATUS_HTTPS_ONLY
        return status
