"""Pipeline 0: one page through Bodhan's hosted Indic-OCR, then Indic-Translate.

    page PDF -> the pipeline's own 200 DPI PNG -> OCR (layout blocks, in reading
    order) -> one translation call for the page -> the HTML fragment the images,
    .docx and merge stages read (translated.html)

Both models are served at POST /v1/chat/completions, each with its own key
(BODHAN_OCR_API_KEY, BODHAN_TRANSLATE_API_KEY). The flat POST /translate route
in Bodhan's docs answers 404. Docs: https://console.bodhan.ai/api-docs/

Neither model takes instructions, so whatever must survive is checked here
rather than asked for: a cut-off translation is never used, a table must come
back with the cells it went out with, and text with no Indian-language script in
it is kept as the OCR read it.
"""
from __future__ import annotations

import base64
import html
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import fitz  # PyMuPDF
import requests
from bs4 import BeautifulSoup

from dashboard.config import (
    BODHAN_BASE_URL,
    BODHAN_OCR_CONCURRENCY,
    BODHAN_TIMEOUT_SECONDS,
    BODHAN_TRANSLATE_CONCURRENCY,
    BODHAN_TRANSLATE_MODEL,
    REPO_ROOT,
    bodhan_ocr_key,
    bodhan_translate_key,
)

# The root first: the script looks for _job_ctl (cancellation) when imported.
for _path in (str(REPO_ROOT), str(REPO_ROOT / "scripts")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
import run_pop_to_docx_updated_pagewise_docx as pop  # noqa: E402

OCR, TRANSLATE = "ocr", "translate"
_KEYS = {OCR: bodhan_ocr_key, TRANSLATE: bodhan_translate_key}
_SLOTS = {
    OCR: threading.BoundedSemaphore(BODHAN_OCR_CONCURRENCY),
    TRANSLATE: threading.BoundedSemaphore(BODHAN_TRANSLATE_CONCURRENCY),
}

RENDER_DPI = 200  # render_pdf_page_to_png_bytes's default; block boxes are in its pixels
OCR_MAX_TOKENS = 4096  # per block; doubled after a 502, which is what a longer block gets
RATE_LIMIT_WAITS = 10  # waits one call may spend on 429s, apart from its attempts
MAX_RATE_LIMIT_WAIT = 300  # seconds
AUTH_GRACE_SECONDS = 600  # a 401 this soon after a success is retried, as the docs advise
MAX_UNTRANSLATED = 0.25  # share of a translation's letters that may still be in the source script
SHORT_TEXT = 60  # shorter than this may be just a local name, rightly left in its own script
MIN_PICTURE_PX = 83  # 30 pt at 200 DPI, the size extract_embedded_images ignores

# Arabic, the Indic blocks, Ol Chiki and Meetei: every script Bodhan reads but Latin.
SOURCE_SCRIPT = re.compile(
    "[؀-ۿݐ-ݿऀ-෿᱐-᱿ꫠ-꫿ꯀ-꯿ﭐ-﷿ﹰ-﻿]"
)
_TABLE = re.compile(r"<table\b.*?</table>", re.S | re.I)
_OUT_OF_CREDIT = re.compile(r"credit|balance|budget|top.?up|wallet|payment", re.I)

_state_lock = threading.Lock()
_paused_until = {OCR: 0.0, TRANSLATE: 0.0}  # monotonic; a 429 holds back every page, not only its own
_last_success: dict[str, float] = {}


class BodhanError(RuntimeError):
    """This page failed and sending the same request again would not help."""


class _TooLong(BodhanError):
    """The input was refused as too long, or the answer was cut off."""


class _Untranslated(BodhanError):
    pass


class _Retry(Exception):
    """This attempt failed; another may not."""


class _RateLimited(Exception):
    def __init__(self, wait: float | None):
        super().__init__("rate limited")
        self.wait = wait


class _AuthFailed(Exception):
    pass


# -- One request ---------------------------------------------------------------

def _send(api: str, body: dict) -> dict:
    """One POST, holding one of the API's slots until it is really over (a call
    given up on still counts at Bodhan). Raises one of the classes above."""
    key = _KEYS[api]()
    if not key:
        raise pop.ApiLimitReached(f"the Bodhan {api} key is not set on the server")
    slot = _SLOTS[api]
    while not slot.acquire(timeout=1.0):
        pop._check_cancel()

    def post():
        try:
            return requests.post(
                f"{BODHAN_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=body,
                timeout=(10, BODHAN_TIMEOUT_SECONDS),
            )
        finally:
            slot.release()

    try:
        resp = pop._run_with_deadline(post, BODHAN_TIMEOUT_SECONDS)
    except TimeoutError:
        raise _Retry(f"no reply within {BODHAN_TIMEOUT_SECONDS}s") from None
    except requests.RequestException as e:
        raise _Retry(f"{type(e).__name__}: {str(e).replace(key, '***')}") from None

    status = resp.status_code
    if status == 200:
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict) or not data.get("choices"):
            raise _Retry("HTTP 200 with no result in it")
        if api not in _last_success:
            limits = {k: v for k, v in resp.headers.items() if k.lower().startswith("x-ratelimit-limit")}
            pop.log(f"Bodhan {api} is answering | limits: {limits or 'not given'}")
        _last_success[api] = time.monotonic()
        return data

    request_id = resp.headers.get("x-request-id")
    detail = f"HTTP {status}: {resp.text[:300].replace(key, '***')}" + (f" (request {request_id})" if request_id else "")
    if status == 402 or (status == 429 and _OUT_OF_CREDIT.search(resp.text)):
        raise pop.ApiLimitReached(f"Bodhan {api} credit is used up -- top up at console.bodhan.ai, then translate again")
    if status == 429:
        try:
            wait = float(resp.headers.get("retry-after", ""))
        except ValueError:
            wait = None
        raise _RateLimited(wait)
    if status in (401, 403):
        raise _AuthFailed(detail)
    if status == 413:
        raise _TooLong(detail)
    if status >= 500 or status == 408:
        raise _Retry(detail)
    raise BodhanError(f"Bodhan {api} refused the request: {detail}")


def _call(api: str, make_body, read, pname: str, attempts: int, retry_wait: float):
    """read(reply) of the first attempt that works. `make_body(attempt)` builds
    the request. `read` may raise _Retry too. Rate-limit waits are not attempts:
    a busy minute must not fail a page."""
    attempt, waits = 1, 0
    while True:
        while (left := _paused_until[api] - time.monotonic()) > 0:
            pop._sleep_cancellable(left)
        pop._check_cancel()
        started = time.perf_counter()
        try:
            result = read(_send(api, make_body(attempt)))
            pop.log(f"{pname} | Bodhan {api} done | attempt {attempt}/{attempts} | "
                    f"duration={pop.format_duration(time.perf_counter() - started)}")
            return result
        except _RateLimited as e:
            waits += 1
            if waits > RATE_LIMIT_WAITS:
                raise BodhanError(f"Bodhan {api} is still rate limited after {RATE_LIMIT_WAITS} waits") from None
            wait = min(max(e.wait if e.wait is not None else retry_wait, 1.0), MAX_RATE_LIMIT_WAIT)
            with _state_lock:
                _paused_until[api] = max(_paused_until[api], time.monotonic() + wait)
            pop.log(f"{pname} | Bodhan {api} rate limit | waiting {wait:.0f}s")
            continue
        except _AuthFailed as e:
            recent = time.monotonic() - _last_success.get(api, float("-inf")) < AUTH_GRACE_SECONDS
            if not recent or attempt >= attempts:
                raise pop.ApiLimitReached(f"Bodhan refused the {api} key ({e})") from None
            why = str(e)
        except (_Retry, _Untranslated) as e:
            if attempt >= attempts:
                if isinstance(e, _Untranslated):
                    raise
                raise BodhanError(f"Bodhan {api} failed {attempts} times (last: {e})") from None
            why = str(e)
        pop.log(f"{pname} | Bodhan {api} attempt {attempt}/{attempts} failed | {why} | waiting {retry_wait}s")
        pop._sleep_cancellable(retry_wait)
        attempt += 1


# -- OCR -----------------------------------------------------------------------

@dataclass
class Block:
    label: str
    text: str
    bbox: list[float] | None = None
    picture: bool = False


def is_table(text: str) -> bool:
    return _TABLE.fullmatch(text.strip()) is not None


def _pieces(text: str) -> list[str]:
    """Text cut at blank lines, with each table one piece."""
    out, at = [], 0
    for m in _TABLE.finditer(text):
        out += re.split(r"\n\s*\n", text[at:m.start()]) + [m.group()]
        at = m.end()
    out += re.split(r"\n\s*\n", text[at:])
    return [p.strip() for p in out if p.strip()]


def read_blocks(reply: dict) -> list[Block]:
    """The page's blocks in reading order, out of one OCR reply. Text holding a
    table and something else becomes a block for each."""
    choice = reply["choices"][0]
    if choice.get("finish_reason") not in (None, "stop"):
        raise _Retry(f"the OCR stopped early ({choice.get('finish_reason')})")
    blocks: list[Block] = []
    for b in sorted(reply.get("blocks") or [], key=lambda b: b.get("order") or 0):
        label, text, bbox = b.get("label") or "", (b.get("text") or "").strip(), b.get("bbox_xyxy")
        if b.get("type") == "Picture" or label in ("Image", "Diagram", "Chart"):
            blocks.append(Block(label, "", bbox, picture=True))
        elif not text:
            blocks.append(Block(label, "", bbox))
            continue
        if not text:
            continue
        for piece in (_pieces(text) if _TABLE.search(text) else [re.sub(r"\n\s*\n", "\n", text)]):
            blocks.append(Block(label if is_table(piece) or label != "Table" else "Paragraph", piece, bbox))
    if not any(b.text for b in blocks):
        # The page text without its layout is still the page text.
        content = (choice.get("message") or {}).get("content") or ""
        blocks += [Block("Paragraph", piece) for piece in _pieces(content)]
    return blocks


def ocr_page(png: bytes, pname: str, attempts: int, retry_wait: float) -> list[Block]:
    url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return _call(
        OCR,
        lambda attempt: {
            "model": "indic-ocr",
            "max_tokens": OCR_MAX_TOKENS * 2 ** (attempt - 1),
            "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}],
        },
        read_blocks, pname, attempts, retry_wait,
    )


# -- Translation ---------------------------------------------------------------

def untranslated_share(text: str) -> float:
    letters = [c for c in re.sub(r"<[^>]+>", " ", text) if not c.isspace()]
    return len(SOURCE_SCRIPT.findall("".join(letters))) / len(letters) if letters else 0.0


def table_shape(table: str) -> list[list[tuple]]:
    """Every row's cells with their spans: what a translation may not change."""
    soup = BeautifulSoup(table, "html.parser")
    return [[(c.get("rowspan", "1"), c.get("colspan", "1")) for c in row.find_all(["td", "th"])]
            for row in soup.find_all("tr")]


def _read_translation(reply: dict) -> str:
    choice = reply["choices"][0]
    text = ((choice.get("message") or {}).get("content") or "").strip()
    reason = choice.get("finish_reason")
    if reason == "length":
        raise _TooLong("the translation was cut off")
    if reason != "stop":
        raise _Retry(f"the translation ended with finish_reason={reason!r}")
    if not text:
        raise _Retry("empty translation")
    text = _PREAMBLE.sub("", pop.clean_html(text).strip()).strip()
    if not text:
        raise _Retry("the translation is only an introduction")
    if (share := untranslated_share(text)) > MAX_UNTRANSLATED:
        raise _Untranslated(f"{share:.0%} of the translation is still in the source script")
    return text


# The model introducing its answer ("Here's the translation of the Hindi text to
# English, following the guidelines provided:"), up to the colon.
_PREAMBLE = re.compile(
    r"\A[*#\s]*(?:(?:sure|certainly|of course|okay|ok)\b[,.!]*\s*)?"
    r"(?:here(?:['\u2019]s| is| are)|below is|the following is)\b(?=[^\n:]*\btranslat)[^\n:]{0,200}:(?:\*\*)?\s*",
    re.I,
)
# **bold** on one line and in one table cell. A mark with no partner, or after a
# letter or number ("12.5**"), is a footnote or significance mark, and stays.
_BOLD = re.compile(r"(?<![\w*])\*\*(?=[^\s*])((?:(?!\*\*|</?t[rdh]\b)[^\n])+)(?<=[^\s*])\*\*(?!\*)")
_HASHES = re.compile(r"^[ \t]*#{1,6}[ \t]+(?=\S)", re.M)


def tidy(label: str, text: str) -> str:
    """A block's final text without the formatting marks the models put in it:
    Markdown, and a page number written as a formula ("$$ \\frac{5}{.} $$")."""
    text = _HASHES.sub("", _BOLD.sub(r"\1", text))
    if label == "Page-number" and re.search(r"[$\\]", text):
        numbers = re.findall(r"\d+", text)
        if len(numbers) == 1:  # with more, which one is the page is a guess
            return numbers[0]
    return text


class _Translator:
    """Translates one page's pieces of text, keeping one answer per piece."""

    def __init__(self, pname: str, attempts: int, retry_wait: float):
        self.pname, self.attempts, self.retry_wait = pname, attempts, retry_wait

    def _ask(self, text: str) -> str:
        # Bodhan's own fixed template (bodhan_genai, mt/templates/prompt.py).
        return _call(
            TRANSLATE,
            lambda attempt: {
                "model": BODHAN_TRANSLATE_MODEL,
                "messages": [{"role": "user", "content": f"Translate the following text into English:\n\n{text}"}],
            },
            _read_translation, self.pname, self.attempts, self.retry_wait,
        )

    def all(self, texts: list[str]) -> list[str]:
        """The English of every piece, in order. Pieces with nothing in an
        Indian-language script stay exactly as they are."""
        todo = [i for i, t in enumerate(texts) if SOURCE_SCRIPT.search(t)]
        out = list(texts)
        for i, english in zip(todo, self._together([texts[i] for i in todo])):
            out[i] = english
        return out

    def _together(self, texts: list[str]) -> list[str]:
        """One call for all of them, which gives the model the page as context;
        the answer is cut back into pieces at its blank lines. If it does not
        come back as the same pieces, each is translated on its own."""
        if not texts:
            return []
        if len(texts) == 1:
            return [self._alone(texts[0])]
        try:
            pieces = _pieces(self._ask("\n\n".join(texts)))
        except _TooLong:
            middle = len(texts) // 2
            return self._together(texts[:middle]) + self._together(texts[middle:])
        except _Untranslated:
            pieces = []
        if len(pieces) != len(texts) or any(is_table(a) != is_table(b) for a, b in zip(texts, pieces)):
            pop.log(f"{self.pname} | translation came back as {len(pieces)} pieces, not {len(texts)} | "
                    f"translating each on its own")
            return [self._alone(t) for t in texts]
        return [self._alone(t) if self._suspect(t, p) else p for t, p in zip(texts, pieces)]

    @staticmethod
    def _suspect(text: str, english: str) -> bool:
        if is_table(text) and table_shape(text) != table_shape(english):
            return True
        return untranslated_share(english) > MAX_UNTRANSLATED

    def _alone(self, text: str) -> str:
        table = is_table(text)
        try:
            english = self._ask(text)
        except _TooLong:
            return self._cells(text) if table else self._halves(text)
        except _Untranslated:
            if table:
                return self._cells(text)
            if len(text) > SHORT_TEXT:
                raise
            pop.log(f"{self.pname} | [WARN] left untranslated (perhaps a name): {text!r}")
            return text
        if table:
            return english if table_shape(text) == table_shape(english) else self._cells(text)
        return re.sub(r"\n\s*\n", "\n", english)

    def _halves(self, text: str) -> str:
        """A single piece too long for one call, cut at a line or sentence end."""
        for sep, parts in (("\n", text.split("\n")), (" ", re.split(r"(?<=[।॥.!?])\s+", text))):
            if len(parts) > 1:
                middle = len(parts) // 2
                return sep.join(self._alone(sep.join(half)) for half in (parts[:middle], parts[middle:]))
        raise BodhanError("a single sentence is too long for Bodhan to translate")

    def _cells(self, table: str) -> str:
        """The table's own markup with only the text of its cells replaced."""
        pop.log(f"{self.pname} | table translated cell by cell")
        soup = BeautifulSoup(table, "html.parser")
        cells = [c for c in soup.find_all(["td", "th"]) if SOURCE_SCRIPT.search(c.get_text())]
        texts = list(dict.fromkeys(c.get_text("\n", strip=True) for c in cells))
        english = dict(zip(texts, self._together(texts)))
        for cell in cells:
            lines = english[cell.get_text("\n", strip=True)].split("\n")
            cell.clear()
            for n, line in enumerate(lines):
                if n:
                    cell.append(soup.new_tag("br"))
                cell.append(line)
        return str(soup)


_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def numbers_in(text: str) -> set[str]:
    """The numbers in a text, whichever script's digits they are written in."""
    text = re.sub(r"<[^>]+>", " ", text)
    text = "".join(str(int(c)) if c.isdecimal() else c for c in text)
    return set(_NUMBER.findall(re.sub(r"(?<=\d),(?=\d)", "", text)))


# -- HTML ----------------------------------------------------------------------

_HEADINGS = {
    "Title": "h1", "Chapter-title": "h1", "Section-title": "h2",
    "Sub-section-title": "h3", "Sub-sub-section-title": "h4",
}
_BULLET = re.compile(r"^\s*[•●▪◦·*\-–]\s+")
_NUMBERED = re.compile(r"^\s*(\d+)[.)]\s+")
_TABLE_TAGS = {"table", "thead", "tbody", "tfoot", "tr", "th", "td", "br"}


def _list_html(lines: list[str]) -> str | None:
    """ul/ol if the first line has a marker (a line without one carries on the
    item above), else None. A list numbered out of order keeps its own numbers."""
    for marker, tag in ((_BULLET, "ul"), (_NUMBERED, "ol")):
        if not (first := marker.match(lines[0])):
            continue
        items, seen = [], []
        for line in lines:
            if m := marker.match(line):
                items.append(html.escape(line[m.end():].strip()))
                seen.append(m.group(1) if tag == "ol" else None)
            else:
                items[-1] += "<br/>" + html.escape(line.strip())
        start = ""
        if tag == "ol":
            begin = int(first.group(1))
            if [int(n) for n in seen] != list(range(begin, begin + len(seen))):
                return None
            start = f' start="{begin}"' if begin != 1 else ""
        return f"<{tag}{start}>" + "".join(f"<li>{item}</li>" for item in items) + f"</{tag}>"
    return None


def _table_html(table: str) -> str:
    """Only table markup, and only its spans: the text came from outside."""
    soup = BeautifulSoup(table, "html.parser")
    for tag in soup.find_all(["script", "style"]):
        tag.decompose()
    for tag in soup.find_all(True):
        if tag.name not in _TABLE_TAGS:
            tag.unwrap()
        else:
            tag.attrs = {k: v for k, v in tag.attrs.items() if k in ("rowspan", "colspan") and str(v).isdigit()}
    soup.find("table")["border"] = "1"
    return str(soup)


def block_html(label: str, text: str) -> str:
    if is_table(text):
        return _table_html(text)
    lines = [line for line in text.split("\n") if line.strip()]
    if tag := _HEADINGS.get(label):
        return f"<{tag}>{html.escape(' '.join(line.strip() for line in lines))}</{tag}>"
    if label == "List" or all(_BULLET.match(line) for line in lines):
        if listed := _list_html(lines):
            return listed
    body = "<br/>".join(html.escape(line.strip()) for line in lines)
    return f"<p><em>{body}</em></p>" if label.endswith("-caption") else f"<p>{body}</p>"


# -- One page ------------------------------------------------------------------

class _Pictures:
    """Cuts pictures out of the page as the OCR saw it. By position rather than
    by the PDF's embedded images, so a scanned page, which is one big image,
    gives its pictures too."""

    def __init__(self, pdf_path: Path):
        self.pdf_path, self.count = pdf_path, 0
        # Not "images": the image stage clears that folder for a page with no placeholder.
        self.folder = pdf_path.parent / "bodhan_images"

    def cut(self, bbox: list[float] | None) -> str:
        """The <figure> for that box of the page, the whole page for None; "" if too small."""
        with fitz.open(self.pdf_path) as doc:
            page = doc[0]
            clip = page.rect
            if bbox is not None:
                clip = fitz.Rect([v * 72 / RENDER_DPI for v in bbox]) & page.rect
                if min(clip.width, clip.height) * RENDER_DPI / 72 < MIN_PICTURE_PX:
                    return ""
            self.count += 1
            name = f"image_{self.count}.png"
            self.folder.mkdir(exist_ok=True)
            page.get_pixmap(dpi=RENDER_DPI, clip=clip).save(self.folder / name)
        return f'<figure><img src="{self.folder.name}/{name}" alt="Image {self.count}"/></figure>'


def _is_blank(png: bytes) -> bool:
    """Every pixel the same. Pixmap.is_unicolor says so too, in 9 seconds a page."""
    pix = fitz.Pixmap(png)
    return pix.samples == pix.samples[:pix.n] * (pix.width * pix.height)


def translate_page(pdf_path: Path, attempts: int, retry_wait: float) -> str:
    """One page PDF -> its English HTML fragment. Raises BodhanError when the
    page failed, pop.ApiLimitReached when no page can succeed (credit, key)."""
    pname = pdf_path.parent.name
    png = pop.render_pdf_page_to_png_bytes(pdf_path, dpi=RENDER_DPI)
    if _is_blank(png):
        return "<p></p>\n"  # a blank page: nothing to read

    pictures = _Pictures(pdf_path)
    blocks = ocr_page(png, pname, attempts, retry_wait)
    if not any(b.text or b.picture for b in blocks):
        blocks = ocr_page(png, pname, attempts, retry_wait)

    texts = [b.text for b in blocks if b.text]
    english = iter(_Translator(pname, attempts, retry_wait).all(texts))
    parts, said = [], []
    for b in blocks:
        if b.text:
            said.append(tidy(b.label, next(english)))
            parts.append(block_html(b.label, said[-1]))
        elif b.picture or b.label not in ("Header", "Footer", "Page-number", "Folio"):
            # A block found but not read (an advertisement, a table) is shown as it looks.
            parts.append(pictures.cut(b.bbox) if b.bbox else "")
        else:
            pop.log(f"{pname} | [WARN] the OCR does not read a page's {b.label}; it is left out")
    parts = [p for p in parts if p]

    if missing := numbers_in("\n".join(texts)) - numbers_in("\n".join(said)):
        pop.log(f"{pname} | [WARN] numbers in the source but not in the English: {sorted(missing)}")
    if not parts:
        pop.log(f"{pname} | [WARN] the OCR found nothing on a page that is not blank; the page is kept as a picture")
        parts = [pictures.cut(None)]
    return "\n".join(parts) + "\n"
