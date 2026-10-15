"""Offline parsing of a user-saved Desuarchive thread document."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
import re
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

from .media import MediaClassification, MediaLink, classify_url


EXTRACTION_VERSION = "1.0.0"


class ExtractionError(ValueError):
    """Base error for invalid extraction input."""


class IncompleteThreadError(ExtractionError):
    """Raised when a caller requires a complete export but has a partial page."""


@dataclass(frozen=True)
class PostRecord:
    """Identity and media observations for one loaded post."""

    number: str
    document_id: str | None
    board: str | None
    links: tuple[MediaLink, ...]


@dataclass(frozen=True)
class ExtractionResult:
    """The complete offline observation, before playlist approval."""

    thread_number: str
    subject: str
    source_url: str
    extracted_at: str
    extractor_version: str
    posts: tuple[PostRecord, ...]
    youtube: tuple[MediaLink, ...]
    export_only: tuple[MediaLink, ...]
    rejected: tuple[MediaLink, ...]
    complete: bool
    incompleteness_reasons: tuple[str, ...]
    expected_post_count: int | None = None

    @property
    def post_order(self) -> tuple[str, ...]:
        return tuple(post.number for post in self.posts)

    @property
    def post_count(self) -> int:
        return len(self.posts)

    @property
    def error_messages(self) -> tuple[str, ...]:
        """Compatibility alias for consumers displaying extraction errors."""

        return self.incompleteness_reasons

    @property
    def media_count(self) -> int:
        return len(self.youtube) + len(self.export_only) + len(self.rejected)

    def require_complete(self) -> "ExtractionResult":
        """Return this result or fail closed when evidence says it is partial."""

        if not self.complete:
            reasons = "; ".join(self.incompleteness_reasons) or "thread export is incomplete"
            raise IncompleteThreadError(reasons)
        return self

    def to_manifest(
        self,
        *,
        playlist_title: str | None = None,
        privacy: str = "private",
        allow_incomplete: bool = False,
    ) -> dict[str, object]:
        """Build a versioned manifest from this observation.

        Incomplete observations are rejected by default.  ``allow_incomplete``
        exists for diagnostics and tests; callers must not use it to trigger a
        YouTube write.
        """

        if not allow_incomplete:
            self.require_complete()
        from .manifest import build_manifest

        return build_manifest(
            thread_number=self.thread_number,
            subject=self.subject,
            source_url=self.source_url,
            extracted_at=self.extracted_at,
            extractor_version=self.extractor_version,
            post_order=self.post_order,
            youtube=[link.as_item() for link in self.youtube],
            export_only=[link.as_item() for link in self.export_only],
            rejected=[link.as_item() for link in self.rejected],
            playlist_title=playlist_title or self.subject or f"Thread #{self.thread_number}",
            privacy=privacy,
            complete=self.complete,
            expected_post_count=self.expected_post_count,
            incompleteness_reasons=self.incompleteness_reasons,
        )


def extract_thread(
    html: str,
    *,
    source_url: str | None = None,
    extracted_at: str | None = None,
    extractor_version: str = EXTRACTION_VERSION,
) -> ExtractionResult:
    """Extract a saved Desuarchive HTML string without any network access."""

    if not isinstance(html, str):
        raise TypeError("html must be a string")
    parser = _DocumentParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception as exc:  # HTMLParser is normally forgiving; fail clearly if not.
        raise ExtractionError(f"could not parse saved HTML: {exc}") from exc

    root = parser.root
    articles = tuple(_post_articles(root))
    op_candidates = tuple(article for article in articles if "post_is_op" in article.classes)
    # A reply is never a safe substitute for the OP.  We can still report the
    # loaded posts and links for diagnostics, but an absent or ambiguous OP
    # marker must make the export incomplete.
    op = op_candidates[0] if len(op_candidates) == 1 else None

    title = _first_text(root, lambda node: node.tag == "title")
    thread_number = _thread_number(articles, title, source_url)
    subject = _subject(op, title)
    canonical_source = _source_url(root, op, thread_number, source_url)
    expected = _expected_post_count(op)

    reasons: list[str] = _thread_identity_reasons(
        articles,
        op_candidates,
        title,
        thread_number,
        canonical_source,
    )
    if not articles:
        reasons.append("no thread posts found")
    if expected is not None and expected != len(articles):
        reasons.append(f"expected {expected} posts but found {len(articles)}")
    ghost_count = sum(1 for article in articles if "post_ghost" in article.classes or "ghost" in article.classes)
    if ghost_count:
        reasons.append(f"found {ghost_count} ghost post(s), indicating omitted or unloaded content")
    reasons.extend(_error_evidence(root, title))

    posts: list[PostRecord] = []
    youtube: list[MediaLink] = []
    export_only: list[MediaLink] = []
    rejected: list[MediaLink] = []
    seen_post_numbers: set[str] = set()
    seen_video_ids: set[str] = set()

    for article in articles:
        number = str(article.attrs.get("id", "")).strip()
        if not number:
            # _post_articles requires an ID, but keeping this guard makes the
            # failure mode explicit if a future archive markup variant changes.
            continue
        if number in seen_post_numbers:
            reasons.append(f"duplicate post number {number}")
        seen_post_numbers.add(number)
        links: list[MediaLink] = []
        for candidate in _post_url_candidates(article):
            classified = classify_url(candidate)
            if classified.classification is MediaClassification.IGNORED:
                continue
            observed = replace(classified, post_number=number)
            links.append(observed)
            if observed.classification is MediaClassification.YOUTUBE:
                if observed.video_id not in seen_video_ids:
                    seen_video_ids.add(observed.video_id or "")
                    youtube.append(observed)
            elif observed.classification is MediaClassification.EXPORT_ONLY:
                # Unlike YouTube playlist items, export-only links are a raw
                # thread record: repeated links remain in first-posted order.
                export_only.append(observed)
            elif observed.classification is MediaClassification.REJECTED:
                rejected.append(observed)
        posts.append(
            PostRecord(
                number=number,
                document_id=article.attrs.get("data-doc-id"),
                board=article.attrs.get("data-board"),
                links=tuple(links),
            )
        )

    # Deduplicate evidence reasons without losing the order in which evidence
    # was found.  This is useful when a malformed export triggers two checks.
    unique_reasons = tuple(dict.fromkeys(reasons))
    return ExtractionResult(
        thread_number=thread_number,
        subject=subject,
        source_url=canonical_source,
        extracted_at=extracted_at or _now_utc(),
        extractor_version=extractor_version,
        posts=tuple(posts),
        youtube=tuple(youtube),
        export_only=tuple(export_only),
        rejected=tuple(rejected),
        complete=not unique_reasons,
        incompleteness_reasons=unique_reasons,
        expected_post_count=expected,
    )


def extract_thread_file(
    path: str | Path,
    *,
    source_url: str | None = None,
    extracted_at: str | None = None,
    extractor_version: str = EXTRACTION_VERSION,
) -> ExtractionResult:
    """Read one user-provided saved page and delegate to :func:`extract_thread`."""

    file_path = Path(path)
    html = file_path.read_text(encoding="utf-8", errors="replace")
    return extract_thread(
        html,
        source_url=source_url,
        extracted_at=extracted_at,
        extractor_version=extractor_version,
    )


# Concise aliases make the public seam discoverable for extension/companion
# integration without duplicating parsing logic.
extract_html = extract_thread
extract_file = extract_thread_file


class _Node:
    __slots__ = ("tag", "attrs", "parent", "children")

    def __init__(self, tag: str, attrs: list[tuple[str, str | None]] | None = None, parent: "_Node" | None = None):
        self.tag = tag
        self.attrs = {key: value or "" for key, value in (attrs or [])}
        self.parent = parent
        self.children: list[_Node | str] = []

    @property
    def classes(self) -> frozenset[str]:
        return frozenset((self.attrs.get("class") or "").split())

    def descendants(self) -> Iterator["_Node"]:
        for child in self.children:
            if isinstance(child, _Node):
                yield child
                yield from child.descendants()

    def text(self, *, visible: bool = False) -> str:
        if visible and self.tag in {"script", "style", "template"}:
            return ""
        return "".join(
            child.text(visible=visible) if isinstance(child, _Node) else child
            for child in self.children
        )


class _DocumentParser(HTMLParser):
    _void_tags = frozenset(
        {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document")
        self._stack: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag.lower(), attrs, self._stack[-1])
        self._stack[-1].children.append(node)
        if tag.lower() not in self._void_tags:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag.lower(), attrs, self._stack[-1])
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self._stack[-1].children.append(data)


def _post_articles(root: _Node) -> Iterator[_Node]:
    for node in root.descendants():
        if not node.attrs.get("id", "").isdigit():
            continue
        if "stub" in node.classes:
            continue
        if "post" in node.classes or "post_is_op" in node.classes or node.attrs.get("data-thread-num"):
            yield node


def _nearest_article(node: _Node | None) -> _Node | None:
    current = node
    while current is not None:
        if current.tag == "article":
            return current
        current = current.parent
    return None


def _post_text_nodes(article: _Node) -> tuple[_Node, ...]:
    found: list[_Node] = []
    for node in article.descendants():
        if "text" not in node.classes or _nearest_article(node) is not article:
            continue
        parent = node.parent
        nested_text = False
        while parent is not None and parent is not article:
            if "text" in parent.classes:
                nested_text = True
                break
            parent = parent.parent
        if not nested_text:
            found.append(node)
    return tuple(found)


_PLAIN_URL_RE = re.compile(r"(?i)(?<![\w@])(?:https?://|//)[^\s<>\"']+")
_TRAILING_URL_PUNCTUATION = ".,;:!?)]}"


def _post_url_candidates(article: _Node) -> Iterator[str]:
    """Yield candidate external links in the post's ``.text`` containers."""

    for text_node in _post_text_nodes(article):
        yield from _walk_link_candidates(text_node)


def _walk_link_candidates(node: _Node) -> Iterator[str]:
    for child in node.children:
        if isinstance(child, str):
            for match in _PLAIN_URL_RE.finditer(child):
                candidate = match.group(0).rstrip(_TRAILING_URL_PUNCTUATION)
                if candidate:
                    yield candidate
            continue
        if child.tag == "a":
            href = child.attrs.get("href", "").strip()
            if _looks_like_url(href):
                yield href
            # The visible anchor text is not scanned again: href is the
            # authoritative URL and scanning would duplicate each link.
            continue
        yield from _walk_link_candidates(child)


def _looks_like_url(value: str) -> bool:
    return bool(re.match(r"(?i)^(?:[a-z][a-z0-9+.-]*://|//)", value))


def _first_text(root: _Node, predicate) -> str:
    for node in root.descendants():
        if predicate(node):
            return _collapse_whitespace(node.text(visible=True))
    return ""


def _thread_number(articles: tuple[_Node, ...], title: str, source_url: str | None) -> str:
    for article in articles:
        value = article.attrs.get("data-thread-num")
        if value and value.isdigit():
            return value
    match = re.search(r"\bThread\s*#\s*(\d+)\b", title, re.IGNORECASE)
    if match:
        return match.group(1)
    if source_url:
        match = re.search(r"/thread/(\d+)(?:/|$)", source_url)
        if match:
            return match.group(1)
    return ""


def _thread_identity_reasons(
    articles: tuple[_Node, ...],
    op_candidates: tuple[_Node, ...],
    title: str,
    thread_number: str,
    source_url: str,
) -> list[str]:
    reasons: list[str] = []
    if not op_candidates:
        reasons.append("missing post_is_op marker; thread identity cannot be verified")
    elif len(op_candidates) > 1:
        reasons.append(
            f"multiple post_is_op markers ({len(op_candidates)}); thread identity is ambiguous"
        )

    for article in articles:
        board = article.attrs.get("data-board", "").strip()
        number = article.attrs.get("id", "").strip() or "unknown"
        if board != "mu":
            observed = board or "missing"
            reasons.append(f"post {number} has invalid data-board {observed!r}; expected 'mu'")

    marked_numbers = {
        value
        for article in articles
        if (value := article.attrs.get("data-thread-num", "").strip())
    }
    if len(marked_numbers) > 1:
        reasons.append(
            "thread identity markers disagree: " + ", ".join(sorted(marked_numbers))
        )
    if thread_number and any(value != thread_number for value in marked_numbers):
        reasons.append(f"thread identity marker does not match thread {thread_number}")

    title_number = _thread_number_from_title(title)
    if title_number and thread_number and title_number != thread_number:
        reasons.append(
            f"thread identity in title ({title_number}) does not match thread {thread_number}"
        )
    source_number = _thread_number_from_url(source_url)
    if source_number and thread_number and source_number != thread_number:
        reasons.append(
            f"thread identity in source URL ({source_number}) does not match thread {thread_number}"
        )
    if source_number and _thread_board_from_url(source_url) != "mu":
        reasons.append("source URL is not the /mu/ thread route")

    if len(op_candidates) == 1 and thread_number:
        op_number = op_candidates[0].attrs.get("id", "").strip()
        if op_number and op_number != thread_number:
            reasons.append(
                f"OP post number {op_number} does not match thread {thread_number}"
            )
    if not thread_number and articles:
        reasons.append("missing thread identity number")
    return reasons


def _subject(op: _Node | None, title: str) -> str:
    if op is not None:
        for node in op.descendants():
            if node.tag in {"h1", "h2"} and "post_title" in node.classes:
                subject = _collapse_whitespace(node.text(visible=True))
                if subject:
                    return subject
    # A title fallback preserves useful context when a reduced/synthetic page
    # omits the OP heading, without pretending the board name is a subject.
    match = re.search(r"\bThread\s*#\s*\d+\s*[-:|]\s*(.+)$", title, re.IGNORECASE)
    return _collapse_whitespace(match.group(1)) if match else ""


def _thread_number_from_title(title: str) -> str:
    match = re.search(r"\bThread\s*#\s*(\d+)\b", title, re.IGNORECASE)
    return match.group(1) if match else ""


def _thread_number_from_url(source_url: str) -> str:
    match = re.search(r"/thread/(\d+)(?:/|$)", source_url)
    return match.group(1) if match else ""


def _thread_board_from_url(source_url: str) -> str:
    match = re.search(r"/([^/]+)/thread/\d+(?:/|$)", source_url)
    return match.group(1) if match else ""


def _source_url(root: _Node, op: _Node | None, thread_number: str, supplied: str | None) -> str:
    if supplied:
        return supplied.strip()
    if op is not None and thread_number:
        for node in op.descendants():
            if node.tag != "a":
                continue
            href = node.attrs.get("href", "")
            if _is_thread_url(href, thread_number):
                parsed = urlsplit(href if not href.startswith("//") else "https:" + href)
                path = parsed.path.rstrip("/") + "/"
                return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    for node in root.descendants():
        if node.tag == "link" and node.attrs.get("rel", "").lower() == "canonical":
            href = node.attrs.get("href", "")
            if href:
                return href.strip()
    return ""


def _is_thread_url(value: str, thread_number: str) -> bool:
    candidate = value if not value.startswith("//") else "https:" + value
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return (
        host == "desuarchive.org"
        or host.endswith(".desuarchive.org")
    ) and bool(re.fullmatch(rf"/mu/thread/{re.escape(thread_number)}/?", parsed.path))


def _expected_post_count(op: _Node | None) -> int | None:
    if op is None:
        return None
    for node in op.descendants():
        if node.attrs.get("title", "").lower().startswith("post count"):
            match = re.search(r"\[\s*(\d+)\s*/", node.text(visible=True))
            if match:
                return int(match.group(1))
    for key in ("data-post-count", "data-total-posts"):
        value = op.attrs.get(key, "")
        if value.isdigit():
            return int(value)
    return None


def _error_evidence(root: _Node, title: str) -> list[str]:
    reasons: list[str] = []
    title_lower = title.casefold()
    if title_lower in {"error", "404", "404 not found", "thread not found"} or title_lower.startswith("error:"):
        reasons.append(f"archive error title: {title}")

    phrase_patterns = (
        r"thread\s+(?:not\s+found|does\s+not\s+exist)",
        r"(?:404\s+)?page\s+not\s+found",
        r"unable\s+to\s+(?:find|load)\s+(?:the\s+)?thread",
        r"error\s+(?:loading|finding)\s+(?:the\s+)?thread",
    )
    visible = _collapse_whitespace(_outside_post_text(root)).casefold()
    for pattern in phrase_patterns:
        match = re.search(pattern, visible)
        if match:
            reasons.append(f"archive error evidence: {match.group(0)}")
            break

    for node in root.descendants():
        classes = node.classes
        if not ({"error", "error-page", "alert-error", "alert-danger"} & classes):
            continue
        nearest_article = _nearest_article(node)
        if nearest_article is not None and nearest_article.attrs.get("id", "").isdigit():
            continue
        text = _collapse_whitespace(node.text(visible=True))
        if text:
            reasons.append(f"error element: {text[:160]}")
            break
    return reasons


def _outside_post_text(root: _Node) -> str:
    """Return visible status text while excluding user-authored post bodies."""

    def visit(node: _Node) -> str:
        if node.tag == "article" and node.attrs.get("id", "").isdigit():
            return ""
        if node.tag in {"script", "style", "template"}:
            return ""
        return "".join(child if isinstance(child, str) else visit(child) for child in node.children)

    return visit(root)


def _collapse_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
