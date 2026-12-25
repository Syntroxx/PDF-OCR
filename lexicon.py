"""Dictionary check and umlaut correction for OCR results.

The word lists come from the Tesseract language models (deu/eng, extracted with dawg2wordlist).
German compounds ("Solidaritätszuschlag") are recognized by putting them together from known words.
"""

import functools
import itertools
import re
import sys
import threading
from pathlib import Path

_APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
WORDLIST_DIR = _APP_DIR / "wordlists"
EDGE_PUNCT = ".,;:!?()[]{}\"'„“”‚‘’«»-–—/*·"
LINKS = ("", "s", "es", "n", "en", "-")
# Short nouns that may end a compound ("Katasteramt", "Kulturart"). Only these: the word lists also contain
# "Hat" and "Und" with a capital (start of a sentence), and "Karteund" should not be a word
SHORT_NOUNS = frozenset("Amt Art Bad Bau Eis Erz Gas Gut Hof Lot Mal Maß Ort Rad Rat See Tag Tal Tor Typ Weg Zug".split())

NUMBER_RE = re.compile(
    r"^[+-]?("
    r"\d{1,3}(\.\d{3})+(,\d+)?"      # 12.345,67
    r"|\d+(,\d+)?"                   # 1234,5
    r"|\d+(\.\d+)?"                  # 12.5
    r"|\d{1,2}\.\d{1,2}\.(\d{2}|\d{4})"  # date
    r"|\d{1,2}:\d{2}(:\d{2})?"       # time
    r")(%|€|°|°C)?$")

# More typical confusions, only applied to words that were read with little confidence,
# so that unknown names do not get "corrected".
GENERAL_CONFUSIONS = [("n", "ri"), ("ri", "n"), ("i", "l"), ("l", "i"), ("I", "l"), ("a", "o"), ("o", "a"),
                      ("rn", "m"), ("m", "rn"), ("c", "e"), ("e", "c"), ("!", "l"), ("|", "l"), ("1", "l"),
                      ("t", "l"), ("l", "t"), ("f", "t"), ("f", "l"), ("i", "t"), ("h", "b"), ("b", "h"), ("0", "o"),
                      ("u", "n"), ("n", "u"), ("a", "g"), ("q", "g"), ("l", "I"), ("ii", "n")]
# Rarer confusions: only if the ones above give no result (otherwise clear cases would become
# ambiguous, such as "arün" -> "grün" or "arun")
RARE_CONFUSIONS = [("/", "l"), ("in", "m"), ("m", "in"), ("t", "f"), ("/", "")]
# Specks above vowels are read as umlauts ("Kündennummer"), even with high confidence, but only
# with a German result (otherwise "vulgär" -> "vulgar")
SPECK_SUBS = [("ä", "a"), ("ö", "o"), ("ü", "u"), ("Ä", "A"), ("Ö", "O"), ("Ü", "U")]

# Typical confusions of Tesseract with umlauts and ß: (read, correct)
CONFUSIONS = [("a", "ä"), ("o", "ö"), ("u", "ü"), ("A", "Ä"), ("O", "Ö"), ("U", "Ü"),
              ("B", "ß"), ("ii", "ü"), ("ii", "ä"), ("i", "ä"), ("ia", "ä"), ("d", "ä"),
              ("é", "ä"), ("á", "ä"), ("6", "ö"), ("R", "ß"), ("f", "ß"), ("fi", "ü"), ("li", "ü"),
              ("ti", "ü"), ("tt", "ü")]
# Pure vowel -> umlaut replacements easily turn words that look valid into other valid
# forms ("zugegangen" -> "zuge|gängen"); they only count for real dictionary hits.
VOWEL_SUBS = {("a", "ä"), ("o", "ö"), ("u", "ü"), ("A", "Ä"), ("O", "Ö"), ("U", "Ü")}
UMLAUT_SUBS = set(CONFUSIONS)


# Spellings without umlauts that are in the Tesseract word lists but in German practically only
# occur as OCR or typing errors. They count as invalid and are corrected.
TRANSLIT = {
    "fur": "für", "uber": "über", "konnen": "können", "mussen": "müssen", "durfen": "dürfen",
    "moglich": "möglich", "moglichst": "möglichst", "moglichkeit": "möglichkeit", "moglichkeiten": "möglichkeiten",
    "nachste": "nächste", "nachsten": "nächsten", "nachster": "nächster", "nachstes": "nächstes",
    "naturlich": "natürlich", "wahrend": "während", "spater": "später", "fruher": "früher",
    "zuruck": "zurück", "uberhaupt": "überhaupt", "gegenuber": "gegenüber", "daruber": "darüber",
    "woruber": "worüber", "hieruber": "hierüber", "dafur": "dafür", "wofur": "wofür", "hierfur": "hierfür",
    "prufung": "prüfung", "prufen": "prüfen", "gepruft": "geprüft", "gebuhr": "gebühr", "gebuhren": "gebühren",
    "losung": "lösung", "losungen": "lösungen", "verhaltnis": "verhältnis", "abhangigkeit": "abhängigkeit",
    "abhangig": "abhängig", "vollig": "völlig", "erwahnt": "erwähnt", "ungefahr": "ungefähr",
    "ubersicht": "übersicht", "uberweisung": "überweisung", "anderung": "änderung", "anderungen": "änderungen",
    "ubernahme": "übernahme", "ubertrag": "übertrag", "ubergabe": "übergabe", "ubung": "übung",
    "ubertragung": "übertragung", "ausfuhrung": "ausführung", "durchfuhrung": "durchführung",
    "fuhrung": "führung", "geschaft": "geschäft", "gultig": "gültig", "gultigkeit": "gültigkeit",
    "regelmassig": "regelmäßig", "gemass": "gemäß", "mochten": "möchten", "betragt": "beträgt",
    "tragt": "trägt", "enthalt": "enthält", "fallt": "fällt", "gefallt": "gefällt", "wurden": None,
    "konnten": None, "hohe": None, "schon": None,
}
TRANSLIT = {k: v for k, v in TRANSLIT.items() if v}

# Typical OCR errors that are in the word lists because those come from web texts
OCR_JUNK = {"dcr", "dic", "cin", "cine", "cinen", "cinem", "ciner", "uud", "rnit", "rnan", "ieh", "iur",
            "tlie", "aud", "dafs", "eiue", "uiit", "ncben", "wcrden", "wcnn", "dcn", "dcm", "dcs", "sicb"}


def _plausible(w):
    """Filters out entries of the word lists that are OCR errors themselves (such as 'Priifung', 'uiid')."""
    lw = w.lower()
    if lw in OCR_JUNK:
        return False
    if "ii" in lw and not ("iie" in lw or lw.endswith("ii") or "iing" in lw):
        return False
    return True


_words = None
_words_lock = threading.Lock()


def _lists():
    """(German, English words), loaded once, even if several pages need them for the first time at the same moment."""
    global _words
    if _words is None:
        with _words_lock:
            if _words is None:
                _words = _load_lists()
    return _words


def _load_lists():
    def load(f):
        p = WORDLIST_DIR / f
        if not p.exists():
            return frozenset()
        return frozenset(w for w in (x.strip() for x in p.read_text(encoding="utf-8-sig").splitlines())
                         if w and not w.startswith("#") and _plausible(w))
    # The technical terms (remote sensing, geoinformatics, image processing) and the user's own words count as
    # German words (eigene_woerter.txt: name of the second list up to version 2.6)
    return (load("deu.word.txt") | load("technical_terms.txt") | load("own_words.txt") | load("eigene_woerter.txt"),
            load("eng.word.txt"))


def available():
    return bool(_lists()[0])


def main_list():
    """Path of the German word list. Without it no word counts as valid any more: recognition runs but reads
    noticeably worse (5 slides: 480 instead of 569 words), and that has to be noticed."""
    return WORDLIST_DIR / "deu.word.txt"


def _lookup(w, S):
    return w in S or w.lower() in S or w.capitalize() in S


def _in_dict(w, german_only=False):
    if w.lower() in TRANSLIT:
        return False
    deu, eng = _lists()
    return _lookup(w, deu) or (not german_only and _lookup(w, eng))


def _compound_tail(right):
    """Last part of a compound: a noun (with a capital in the dictionary) or a longer word (such as "freundlich").
    Short entries in lower case are often rubbish in the word list ("tert")."""
    deu = _lists()[0]
    cap = right[0].upper() + right[1:].lower() if not right.isupper() else right.capitalize()
    if cap.lower() in TRANSLIT or right.lower() in TRANSLIT:
        return False
    return cap in deu or (len(right) >= 6 and right.lower() in deu)


def _compound_head(left):
    """First part of a compound: with a capital in the dictionary (noun) or at least 5 letters long. Short entries that only exist in
    lower case are often abbreviations and syllables ("ausw", "abge", "nung", "beit"); with them "Auswerlemethoden"
    ("ausw" + "Erle" + "methoden") counted as a word, but "Auswertemethoden" did not."""
    if not _in_dict(left, german_only=True):
        return False
    return len(left) >= 5 or (left[0].upper() + left[1:].lower()) in _lists()[0]


@functools.lru_cache(maxsize=200_000)
def _compound(w, depth=0):
    """True if w consists of German dictionary words (>= 4 letters each) with linking letters."""
    if depth > 2 or len(w) < 8:
        return False
    for i in range(4, len(w) - 2):
        if not _compound_head(w[:i]):
            continue
        for link in LINKS:
            if not w[i:].startswith(link):
                continue
            right = w[i + len(link):]
            if len(right) < 3 or (len(right) == 3 and (right[0].upper() + right[1:].lower()) not in
                                  (SHORT_NOUNS if not link else _lists()[0])):
                continue   # 3 letters only as a noun (Weg, Tag, Amt …)
            if link != "-" and right[0].isupper() and not w.isupper():
                continue   # "AmtsgerichtDamen" is not a compound
            if not w.isupper() and any(c.isupper() for c in right[1:]):
                continue   # capital in the middle of a part
            if _compound_tail(right) or _compound(right[0].upper() + right[1:], depth + 1):
                return True
    return False


def core_of(token):
    return token.strip(EDGE_PUNCT)


@functools.lru_cache(maxsize=200_000)
def is_valid(token):
    """Valid word or number? An empty core (just punctuation) counts as invalid."""
    core = core_of(token)
    if not core:
        return False
    if NUMBER_RE.match(core):
        return True
    if core.lower() in TRANSLIT:
        return False
    if any(c.isdigit() for c in core):
        return False
    if _in_dict(core):
        return True
    if core[:2] in ("un", "Un") and len(core) >= 7 and _in_dict(core[2:].lower(), german_only=True):
        return True      # negation: "unversiegelte", "Unwichtig"
    if "-" in core:  # compounds with a hyphen: all parts valid
        parts = [p for p in core.split("-") if p]
        short = lambda p: len(p) <= 2 and p.isalnum() and p[0].isupper()   # B-Methode, E-Mail, A4-Blatt
        return (len(parts) > 1 and all(_in_dict(p) or _compound(p) or short(p) for p in parts)
                and not all(short(p) for p in parts))
    return _compound(core) or (core.isupper() and _compound(core.capitalize()))


def in_dictionary(token):
    """Is the word itself in the dictionary (without being put together from parts)?"""
    core = core_of(token)
    return bool(core) and _in_dict(core)


def is_german(token):
    """Is the word in the German dictionary (or a German compound)?"""
    core = core_of(token)
    return bool(core) and (_in_dict(core, german_only=True) or _compound(core))


def is_english(token):
    """Is the word only in the English dictionary and not in the German one?"""
    core = core_of(token)
    return bool(core) and _lookup(core, _lists()[1]) and not is_german(core)


# Frequent function words: they decide whether a page is English. The word lists are no use for this: many English
# words also count as German there ("and", "the", "your" through compounds or loanwords).
_FUNCTION_EN = frozenset("the and of to is are for with that this you your be it an or by from at which what have has can will "
                     "not".split())
_FUNCTION_DE = frozenset("der die das und ist sind mit für von zu den dem des ein eine einer nicht auf im es sich auch als wird "
                     "werden oder bei nach".split())
_ENGLISH_I = re.compile(r"[l|!1]['’](d|m|ve|ll)")      # "l’d", "|'m" -> "I’d", "I'm" (Tesseract deu reads the English I as l or |)


def english_page(texts):
    """Mostly English text (words of a page)? At least 8 English function words and more than twice as many as German
    ones."""
    en = de = 0
    for t in texts:
        c = core_of(t).lower()
        en += c in _FUNCTION_EN
        de += c in _FUNCTION_DE
    return en >= 8 and en > 2 * de


def correct(token, conf=100.0, max_subs=2, english=False):
    """Corrects reading errors if the word is invalid but exactly one variant with a few typical replacements
    gives a valid word. Umlaut and ß errors always (Tesseract is often wrongly sure about them), other
    confusions only in words that were read with little confidence.
    english: the page is mostly English (english_page); then English words such as "fur" stay as they are, umlauts and ß
    are never put in ("Uber" stays), and "l’d", "|'m" … become "I’d", "I'm" again (Tesseract deu reads the English I in
    sans-serif type as l or |). A "|" on its own stays: it is just as often a line of a table."""
    if english and _ENGLISH_I.fullmatch(token):
        return "I" + token[1:]
    if conf < 90 and token[-1:] in "!|" and len(token) > 3 and token[:-1].isalpha():
        token = token[:-1] + "l"          # "Zahlungszie!" -> "Zahlungsziel"
    core = core_of(token)
    if len(core) < 3 or is_valid(token) or sum(c.isdigit() for c in core) > 1:
        return token
    pre = token[:len(token) - len(token.lstrip(EDGE_PUNCT))]
    post = token[len(token.rstrip(EDGE_PUNCT)):]
    if english and _lookup(core, _lists()[1]):
        return token                      # "fur", "uber" … are correct on English pages
    t = None if english else TRANSLIT.get(core.lower())
    if t:
        fixed = t.upper() if core.isupper() else (t[0].upper() + t[1:] if core[0].isupper() else t)
        return pre + fixed + post
    # General confusions only in words read with little confidence; in longer words also up to 95 %
    # confidence (Tesseract is often wrongly sure about "Protokall" or "Kalibnerung"), but then only
    # a single replacement
    general = conf < 90 or (conf < 95 and len(core) >= 7)
    tiers = [CONFUSIONS + (GENERAL_CONFUSIONS if general else []),
             CONFUSIONS + (GENERAL_CONFUSIONS + RARE_CONFUSIONS if general else []) + SPECK_SUBS]
    for subs in tiers:
        if english:
            subs = [s for s in subs if not any(c in "äöüßÄÖÜ" for c in s[1])]
        best = _search(core, subs, conf, max_subs)
        if best is not None:
            return pre + best + post if best else token
    return token


def _search(core, subs, conf, max_subs):
    """Looks for exactly one valid reading with a few replacements. -> word, "" (ambiguous) or None."""
    sites = []  # (position, length, replacement)
    for src, dst in subs:
        start = core.find(src)
        while start != -1:
            sites.append((start, len(src), dst))
            start = core.find(src, start + 1)
    speck = set(SPECK_SUBS)
    for n in range(1, max_subs + 1):
        found = set()
        for combo in itertools.combinations(sites, n):
            spans = sorted(combo)
            if any(a[0] + a[1] > b[0] for a, b in zip(spans, spans[1:])):
                continue  # overlapping replacements
            if any(dst == "ß" and (pos == 0 or not core[pos - 1].isalpha()) for pos, ln, dst in spans):
                continue  # no word begins with ß
            cand, last = [], 0
            for pos, ln, dst in spans:
                cand.append(core[last:pos])
                cand.append(dst)
                last = pos + ln
            cand.append(core[last:])
            cand = "".join(cand)
            if not is_valid(cand):
                continue
            used = [(core[pos:pos + ln], dst) for pos, ln, dst in spans]
            if ("/", "") in used and not _in_dict(cand):
                continue  # slash between two words ("said/mentioned", "MIDDLE/MAIN"), not a reading error
            if any(u in speck for u in used) and (n > 1 or not is_german(cand)):
                continue  # umlaut dots: only one at a time and only with a German result
            umlaut_only = all(u in UMLAUT_SUBS for u in used)
            vowel_only = all(u in VOWEL_SUBS for u in used)
            if not umlaut_only and conf >= 90 and n > 1:
                continue  # read with confidence: at most one general replacement
            if not _in_dict(cand) and "-" not in cand:
                # only valid as a compound: too uncertain with several replacements ("postalische" ->
                # "pastatische"); a single replacement in the middle of a long word is clear enough, however
                # ("Arbeitsiosenversicherung" -> "Arbeitslosenversicherung"), but not in the
                # ending, where inflected forms are missing ("Unversiegelte" stays)
                long_single = n == 1 and len(core) >= 10 and spans[0][0] + spans[0][1] <= len(core) - 3
                if vowel_only or (not umlaut_only and not long_single):
                    continue
            found.add(cand)
        if len(found) == 1:
            return found.pop()
        if found:  # ambiguous -> rather change nothing
            return ""
    return None
