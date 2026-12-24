"""How a book is named on the device.

Extracted from the native host so the CLI, the TUI, the host and the tests all
agree. If sync, status and remove ever disagreed about what a book is called on
the device, the shelf would show phantom entries and remove would miss.
"""
import re
import unicodedata
from pathlib import Path

AUDIO_EXT = {".m4b", ".m4a", ".mp3", ".flac", ".wav", ".ogg", ".opus"}

# The device is usually FAT32 and the player's firmware is usually fussy.
_RESERVED = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Rockbox opens nothing whose full path passes 260 bytes, and Windows Explorer
# nothing past 260 characters; a book's folder and the part inside it once
# came to 268. Two names this long leave the books folder ample room under that.
# The cap is in UTF-8 bytes because that is how Rockbox counts: it keeps a
# path as UTF-8 in a 260-byte buffer (MAX_PATH, firmware/include/fs_defines.h).
# Windows and FAT count UTF-16 units, never more than UTF-8 bytes, so the one
# cap holds for both. An ASCII name is one byte a character, as before.
MAX_NAME = 80

# Names Windows keeps for devices, with any extension after them: it will not
# create "CON" or "NUL.txt" on a card, wherever the card was written. The list
# is Microsoft's ("Naming Files, Paths, and Namespaces"); its superscript-digit
# forms are folded to digits by NFKD before this sees them.
_DEVICE = re.compile(r"(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]) *(?=\.|$)", re.I)

# "(Full Cast)" at the end of a name is often all that tells two editions apart.
_TAG = re.compile(r" \([^()]{1,18}\)\Z")


def nfc(name):
    """A name as this tool writes and indexes it: composed (NFC).

    macOS lists names decomposed (NFD) on a FAT or exFAT card, so "й" or a
    kana with its dakuten comes back as two characters, and Chrome's folder
    access may do the same. Each name read from the player is put in this
    form before it is compared with a record's name or a new one; the file
    itself keeps the name it has, and is reached by it."""
    return unicodedata.normalize("NFC", name)


def size(s):
    """How long a name is where the limit is set: in UTF-8 bytes."""
    return len(str(s).encode("utf-8", "surrogatepass"))


def letters(s):
    """`s` with accented Latin folded to plain ASCII and other scripts kept.

    NFKD splits an accented letter into its base and its marks. A mark on an
    ASCII base is dropped, so "Chödrön" is "Chodron" as it always was; a
    letter or digit that has no ASCII form - Cyrillic, Greek, Japanese, "ø" -
    is kept with its marks, where it used to be dropped and leave a title with
    nothing in it. Punctuation and symbols outside ASCII still go: curly
    quotes, dashes and emoji are in names already on players. FAT and exFAT
    store long names as UTF-16, and Rockbox reads them as UTF-8.

    Which characters are letters is the Unicode version's of this Python:
    13.0 in 3.9, newer in later ones, and Chrome's (folder.js) is newer still.
    A letter added since - Vithkuqi, Toto, Kawi, a few hundred CJK and others,
    none in a common title - is kept by the newer and dropped by the older,
    so the two name such a book a little differently. A book this tool
    copied is found by its record whatever its name, so only a new copy's
    name differs, and one put there by hand is matched by its tags instead of
    its name. A table of Unicode 13's letters would hold the two together,
    at the cost of shipping and keeping one; for so rare a title it is not
    worth it."""
    out = []
    marks = False          # whether a mark here belongs to a letter kept
    for c in unicodedata.normalize("NFKD", str(s or "")):
        kind = unicodedata.category(c)[0]
        if c < "\x80":
            out.append(c)
            marks = False
        elif kind == "M":
            if marks:
                out.append(c)
        elif kind in "LN":
            out.append(c)
            marks = True
        else:
            marks = False
    return unicodedata.normalize("NFC", "".join(out))


def _head(s, n):
    """The longest start of `s` within `n` bytes, not ending between a letter
    and a mark of it."""
    end = used = 0
    for c in s:
        used += size(c)
        if used > n:
            break
        end += 1
    while 0 < end < len(s) and unicodedata.category(s[end])[0] == "M":
        end -= 1
    return s[:end]


def clean(s):
    """Filesystem-safe. FAT32 forbids several characters outright, and simple
    player firmware dislikes exotic ones: see letters()."""
    s = _RESERVED.sub("", letters(s))
    # Windows drops dots and spaces from the end of a name, so "Book." and
    # "Book" would be one file there, and ".." none it can open.
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    m = _DEVICE.match(s)
    if m:
        s = s[:m.end(1)] + "_" + s[m.end(1):]
    return s or "Untitled"


def fit(s, n=MAX_NAME):
    """`s` cut to at most `n` bytes of UTF-8 (see MAX_NAME).

    The cut falls at a " - " near the end if there is one, else at a space,
    and never leaves a "(" open. A short tag closing the name, such as
    "(Full Cast)", is kept: the cut is made before it instead.
    """
    if size(s) <= n:
        return s
    tag = _TAG.search(s)
    if tag and size(tag.group()) <= n // 4:
        return fit(s[:tag.start()], n - size(tag.group())) + tag.group()
    cut = _head(s, n)
    for sep in (" - ", " "):
        at = cut.rfind(sep)
        if at >= 0 and size(cut[:at]) >= n // 2:
            cut = cut[:at]
            break
    if cut.count("(") > cut.count(")") and size(cut[:cut.rfind("(")]) >= n // 2:
        cut = cut[:cut.rfind("(")]
    return cut.rstrip(" -,.") or _head(s, n)


def human(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f}{u}" if u == "B" or n >= 10 else f"{n:.1f}{u}"
        n /= 1024
    return f"{n:.0f}PB"


def out_ext(path, rename_m4b=True):
    """The extension a file should have on the device.

    The whole point of the tool: an .m4b IS an MP4/AAC container, and a player
    that rejects one is refusing the extension, not the codec.
    """
    e = Path(path).suffix.lower()
    return ".m4a" if (rename_m4b and e == ".m4b") else e


def source_ext(name):
    """Undo out_ext when pushing a file back to the server."""
    return ".m4b" if Path(name).suffix.lower() == ".m4a" else Path(name).suffix.lower()


def safe_subdir(s):
    """Reduce a configured subdir to a relative path that cannot escape."""
    parts = []
    for raw in re.split(r"[\\/]+", str(s or "")):
        if not raw or raw in (".", ".."):
            continue
        p = clean(raw)
        if p and p != "Untitled":
            parts.append(p)
    return Path(*parts) if parts else Path("AUDIOBOOKS")


def legacy_subdir(s):
    """The books folder as safe_subdir named it before names kept letters
    outside ASCII: "Lydbøker" was "Lydbker", and "Аудиокниги", with nothing
    left, AUDIOBOOKS. Only for finding a folder made then
    (device.books_subdir); nothing new is named by it."""
    parts = []
    for raw in re.split(r"[\\/]+", str(s or "")):
        if not raw or raw in (".", ".."):
            continue
        p = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode()
        p = re.sub(r"\s+", " ", _RESERVED.sub("", p)).strip()
        if p and p != "Untitled":
            parts.append(p)
    return Path(*parts) if parts else Path("AUDIOBOOKS")


def target_name(book, folder_template="{author} - {title}"):
    """The on-device folder/file stem for a book.

    `book` is anything with title/author/series/narrator keys - a server item
    or a device entry, so a round trip lands on the same name.
    """
    def render(author):
        name = (folder_template or "{author} - {title}")
        for key in ("author", "title", "series", "narrator"):
            name = name.replace("{%s}" % key, str((author if key == "author" else book.get(key)) or ""))
        # Cleaned again: stripping the separator can leave a name ending in
        # a dot, or one Windows keeps for a device.
        return clean(clean(name).strip(" -"))

    author = str(book.get("author") or "")
    name = render(author)
    # Co-authors, editors and illustrators can fill a name on their own, and
    # the cut would then take the title: a name too long keeps the first author.
    if size(name) > MAX_NAME and "," in author:
        name = render(author.split(",")[0])
    return fit(name)


def free_name(name, item, taken):
    """`name`, unless another book already holds it on the device.

    Two editions of one book - a full-cast recording and a single narrator -
    have the same author and title, so the template gives them the same
    name, and copying the second used to overwrite or merge into the first.
    The second gets the narrator added instead, or a number when that does
    not tell them apart.

    `taken` maps each name in use to the library item that holds it, or to
    None for something on the device this tool did not put there. That is
    left as it always was: most likely it is this same book, copied by hand.
    Names are compared ignoring case, as FAT32 and exFAT players do.
    """
    me = item.get("id")
    taken = {k.lower(): v for k, v in taken.items()}
    if taken.get(name.lower(), me) in (me, None):
        return name
    # clean() says "Untitled" when nothing survives it - a narrator of only
    # punctuation - and that tells two editions apart no better than a number.
    narrator = clean(item.get("narrator")) if item.get("narrator") else ""
    if narrator == "Untitled":
        narrator = ""
    # The name is cut to leave room for what tells it apart, so that stays.
    with_tail = lambda tail: fit(name, MAX_NAME - size(tail)) + tail   # noqa: E731
    tries = []
    if narrator and narrator.lower() not in name.lower():
        tries.append(with_tail(f" ({fit(narrator, 30)})"))
    tries += [with_tail(f" ({n})") for n in range(2, 1000)]
    for t in (clean(t) for t in tries):
        if taken.get(t.lower(), me) == me:
            return t
    raise ValueError(f"no free name for {name!r} on the device")


def _fold(s):
    """Lowercase, accents off Latin letters, punctuation-free, articles dropped."""
    s = letters(s).lower().strip()
    # Drop a trailing article *before* punctuation goes, so the comma in
    # "Hobbit, The" is still there to anchor on.
    s = re.sub(r",\s*(the|a|an)\s*$", "", s)
    # Anything letters() kept beyond ASCII is a letter, a digit or a mark.
    s = re.sub(r"[^a-z0-9 \x80-\U0010ffff]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^(the|a|an) ", "", s)
    return re.sub(r"\s+(the|a|an)$", "", s)


def norm_key(title, author=""):
    """A loose key for matching a side-loaded book against the server.

    Only used when the sidecar index has no record of a book - which means
    someone put it on the device by hand, so the only evidence is its tags.

    The author half drops spaces entirely: initials and apostrophes are written
    every which way ("J.R.R. Tolkien", "JRR Tolkien", "L'Engle", "LEngle") and
    the author is only ever a tie-breaker alongside the title anyway.

    None when nothing of the title is left to match on: a key of "" would
    pair every such book with every other.
    """
    t = _fold(title)
    return (t, _fold(author).replace(" ", "")) if t else None
