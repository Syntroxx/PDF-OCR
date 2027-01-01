"""Old German handwriting (Kurrent, Sütterlin). The model Kurrent Transcriber reads a whole page and returns its text line by line, without saying where
the lines are. PaddleOCR cannot read this script, but it finds every line. Here both are put together: every line of text gets its line on the page,
and every word its place between the gaps of the writing. All coordinates are pixels of the upright page image."""
import dataclasses
import difflib
import math

import cv2
import numpy as np

UNREADABLE = 0.8          # PaddleOCR is less sure than that of a page: it cannot read the writing. Print 0.99, modern handwriting 0.93 on average (one page
                          # in ten below 0.8, the ones that are hard to read), Kurrent 0.07 to 0.68, sometimes more. (0.7 missed 2 of 40 pages in Kurrent, even
                          # with the share of unknown words as a second sign: a page that is missed is lost, a page asked for in vain costs three seconds)
UNREADABLE_SURELY = 0.7   # ... and below that it is almost always old script (25 of 28 pages). In between it is mostly modern handwriting that is hard to read
LINES_MIN = 4             # so many wide lines at least; a signature or a note is no page
PASSAGE_MIN = 3           # so many lines one below the other are a passage in old script on a printed page
PASSAGE_GAP = 2.5         # ... if the gap between them is less than so many times their height (one that PaddleOCR is sure of by chance may stand in between)
FILLED = 0.7, 0.6         # share of a block that the boxes of its lines cover, and of its width that they take up: handwriting 0.88 to 1.07 and 0.87 to 0.94, drawings and
                          # photos with text in them at most 0.60 and 0.36
READABLE = 0.9            # a line that PaddleOCR is this sure of is print or clear writing: it stays if the model reads (almost) the same there
SAME = 0.75               # ... that is, at least this similar


@dataclasses.dataclass
class Row:
    """A line on the page: left and right end, height of its middle at both ends, height of the line without its slope, what PaddleOCR has read there and how
    sure it is"""
    x0: float
    x1: float
    left: float
    right: float
    height: float
    text: str = ""
    score: float = 0.0

    def middle(self, x):
        return self.left + (self.right - self.left) * (min(max(x, self.x0), self.x1) - self.x0) / max(1.0, self.x1 - self.x0)

    def contains(self, x, y):
        return self.x0 - self.height / 2 <= x <= self.x1 + self.height / 2 and abs(y - self.middle(x)) <= self.height / 2


def lines_on_page(lines, frame=None):
    """Answer of PaddleOCR ([text, score, box, parts, quadrilateral], …; frame: the part of the page it has seen) -> [(text, score, quadrilateral)]"""
    ox, oy = (frame[0], frame[1]) if frame else (0, 0)
    out = []
    for text, score, box, _, *quad in lines or []:
        q = quad[0] if quad and quad[0] and len(quad[0]) == 4 else [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]]
        out.append((text, float(score), [(x + ox, y + oy) for x, y in q]))
    return out


def turned(lines, degrees, width, height):
    """The lines after the image (width x height) has been turned counterclockwise by degrees"""
    turn = {90: lambda x, y: (y, width - x), 180: lambda x, y: (width - x, height - y), 270: lambda x, y: (height - y, x)}.get(degrees)
    if turn is None:
        return lines
    # the first corner of a quadrilateral is the upper left one in the direction of reading: unknown here, so sort it anew
    return [(text, score, _corners([turn(x, y) for x, y in q])) for text, score, q in lines]


def _corners(q):
    """Upper left, upper right, lower right, lower left"""
    left = sorted(q)[:2]
    right = sorted(q)[2:]
    return [min(left, key=lambda p: p[1]), min(right, key=lambda p: p[1]), max(right, key=lambda p: p[1]), max(left, key=lambda p: p[1])]


def _size(q):
    return math.dist(q[0], q[1]), (math.dist(q[0], q[3]) + math.dist(q[1], q[2])) / 2


def sideways(lines):
    """Do most of the long lines stand upright (page turned by 90° or 270°)?"""
    long = [(max(x for x, _ in q) - min(x for x, _ in q), max(y for _, y in q) - min(y for _, y in q)) for _, _, q in lines]
    return sum(h - w for w, h in long if max(w, h) > 3 * min(w, h)) > 0


def certainty(lines):
    """(how sure PaddleOCR is of the wide lines, weighted by their length; number of these lines)"""
    sizes = [(score, max(_size(q)), min(_size(q))) for _, score, q in lines]
    longest = max((w for _, w, _ in sizes), default=0)
    wide = [(score, w) for score, w, h in sizes if w > 0.25 * longest and w > 3 * h]
    return (sum(s * w for s, w in wide) / sum(w for _, w in wide) if wide else 1.0), len(wide)


def unreadable(lines):
    """Is this a page of writing that PaddleOCR finds but cannot read?"""
    sure, n = certainty(lines)
    return n >= LINES_MIN and sure < UNREADABLE


def doubtful(lines):
    """Unreadable, but probably modern handwriting?"""
    return unreadable(lines) and certainty(lines)[0] >= UNREADABLE_SURELY


def passages(lines, width, height, least=PASSAGE_MIN, known=()):
    """Groups of neighbouring lines that PaddleOCR finds but cannot read, on a page (width x height) that it can read otherwise: passages in old script among
    print. least: so many lines at least, one below the other; known: boxes that have already been read.
    -> [((x0, y0, x1, y1) of the passage, its lines as in lines), …]"""
    boxes = [(min(x for x, _ in line[2]), min(y for _, y in line[2]), max(x for x, _ in line[2]), max(y for _, y in line[2]), line) for line in lines]
    longest = max((b[2] - b[0] for b in boxes), default=0) if least > 1 else 0
    bad = [b for b in boxes if b[4][1] < UNREADABLE and not any(_in_box(b, k) for k in known)]
    wide = sorted((b for b in bad if b[2] - b[0] > max(0.25 * longest, (3 if least > 1 else 2) * (b[3] - b[1]))), key=lambda b: b[1])
    groups = neighbours(wide)
    found = []
    groups, short = [g for g in groups if len(g) >= least], [b for b in bad if b not in wide]
    for g in groups:
        high = _high(g)
        while True:                                              # short lines above, below and beside them
            x0, y0, x1, y1 = _around(g)
            more = [b for b in short if _in_box(b, (x0 - high, y0 - high, x1 + high, y1 + high)) or b[2] - b[0] > 1.2 * (b[3] - b[1]) and _together((x0, y0, x1, y1), b, high)]
            if not more:
                break
            short = [b for b in short if b not in more]
            g += more
        # a little more than that, but not the readable lines above and below
        beside = [b for b in boxes if b[4][1] >= UNREADABLE and min(b[2], x1) > max(b[0], x0)]
        above = max((b[3] for b in beside if (b[1] + b[3]) / 2 < y0), default=0)
        below = min((b[1] for b in beside if (b[1] + b[3]) / 2 > y1), default=height)
        found.append([max(0, x0 - high / 2), max(0, min(y0, above + 1), y0 - high / 2), min(width, x1 + high / 2), min(height, max(y1, below - 1), y1 + high / 2)])
    for i, a in enumerate(found):                                # two columns: lines of the one that stick out into the other must not be read twice
        for j, b in enumerate(found[i + 1:], i + 1):
            across, down = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
            if across > 0 and down > 0:
                k = 0 if across < down else 1
                first, second = (a, b) if a[k] + a[k + 2] < b[k] + b[k + 2] else (b, a)
                start, end = max(a[k], b[k]), min(a[k + 2], b[k + 2])
                both = groups[i] + groups[j]
                cuts = [(start + end) / 2] + [v for q in both for v in (q[k], q[k + 2]) if start <= v <= end]
                first[k + 2] = second[k] = min(cuts, key=lambda v: sum(max(0, min(v - q[k], q[k + 2] - v)) for q in both))      # through as little as possible
    found = [tuple(int(v) for v in box) for box in found if box[2] - box[0] >= 1 and box[3] - box[1] >= 1]
    return [(box, [b[4] for b in boxes if _in_box(b, box)]) for box in found]


def neighbours(boxes, between=()):
    """Boxes [(x0, y0, x1, y1, …)] in groups that lie below or beside each other. between: other boxes, whose middle must not get into a group"""
    def together(a, b, high=None):
        x0, y0, x1, y1 = _around([a, b])
        return _together(a, b, high) and not any(_in_box(c, (x0, y0, x1, y1)) for c in between)
    groups = []
    for b in sorted(boxes, key=lambda b: b[1]):
        near = [g for g in groups if any(together(c, b) for c in g)]
        groups = [g for g in groups if g not in near] + [[c for g in near for c in g] + [b]]
    while pair := next(((g, k) for i, g in enumerate(groups) for k in groups[i + 1:] if together(_around(g), _around(k), _high(g + k))), None):
        groups = [g for g in groups if g is not pair[0] and g is not pair[1]] + [pair[0] + pair[1]]
    return groups


def overlooked(lines, blocks):
    """Text that PaddleOCR has found (lines as from lines_on_page) outside all blocks of the layout [(x0, y0, x1, y1)], two lines or more: the layout model overlooks
    faint handwriting -> [(x0, y0, x1, y1)]"""
    free = [b for b in ((min(x for x, _ in q), min(y for _, y in q), max(x for x, _ in q), max(y for _, y in q)) for _, _, q in lines) if not any(_in_box(b, k) for k in blocks)]
    out = []
    for g in neighbours(free, blocks):
        if len(g) >= 2:
            (x0, y0, x1, y1), rim = _around(g), 0.3 * _high(g)
            out.append((x0 - rim, y0 - rim, x1 + rim, y1 + rim))
    return out


def filled(lines, block):
    """Do lines of text (as from lines_on_page) fill this part of the page (x0, y0, x1, y1)? Three at least, most of them almost as wide as the block"""
    inside = [b for b in ((min(x for x, _ in q), min(y for _, y in q), max(x for x, _ in q), max(y for _, y in q)) for _, _, q in lines) if _in_box(b, block)]
    width, height = block[2] - block[0], block[3] - block[1]
    return (len(inside) >= 3 and sum((b[2] - b[0]) * (b[3] - b[1]) for b in inside) >= FILLED[0] * width * height
            and float(np.median([b[2] - b[0] for b in inside])) >= FILLED[1] * width)


def _around(boxes):
    return min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)


def _high(boxes):
    return float(np.median([b[3] - b[1] for b in boxes]))


def _in_box(b, box):
    return box[0] <= (b[0] + b[2]) / 2 < box[2] and box[1] <= (b[1] + b[3]) / 2 < box[3]


def _together(a, b, high=None):
    """Is the one box below the other, or beside it at the same height?"""
    return (min(a[2], b[2]) - max(a[0], b[0]) >= 0.5 * min(a[2] - a[0], b[2] - b[0])
            and max(a[1], b[1]) - min(a[3], b[3]) < PASSAGE_GAP * (high or max(a[3] - a[1], b[3] - b[1])))


def columns(lines, page_ink):
    """The rows of the page, column by column: [rows of the text] or [rows of the text, rows of the margin]. Where notes stand in the margin, PaddleOCR often
    takes them and the line next to them for one, joins two lines or misses one; the regular distance of the lines and the ink show what is missing."""
    parts = []
    for text, score, q in lines:
        w, h = _size(q)
        if h >= 4 and w >= 0.6 * h:
            parts.append(Row(min(q[0][0], q[3][0]), max(q[1][0], q[2][0]), (q[0][1] + q[3][1]) / 2, (q[1][1] + q[2][1]) / 2, h, text, score))
    if not parts:
        return []
    long = [r for r in parts if r.x1 - r.x0 > 4 * r.height] or parts
    script = [r for r in long if r.score < UNREADABLE]
    usual = float(np.median([r.height for r in (script if len(script) >= 3 else long)]))         # (a printed heading is often smaller than the writing)
    parts = [r for r in parts if r.height < 1.9 * usual or r.score >= UNREADABLE]                # (two or more lines in one box: they are found again below)
    cut = _margin(parts, page_ink, usual)
    if cut is None:
        return [_complete(rows(parts), page_ink)]
    sides = [], []
    for r in parts:
        for side, x0, x1 in ((0, r.x0, min(r.x1, cut)), (1, max(r.x0, cut), r.x1)):
            if x1 - x0 > (0.6 * r.height if x1 - x0 == r.x1 - r.x0 else 1.5 * r.height):         # (what only sticks out over the cut is not a line of its own)
                sides[side].append(dataclasses.replace(r, x0=x0, x1=x1, left=r.middle(x0), right=r.middle(x1)))
    out = [_complete(rows(s), page_ink) for s in sides]
    return sorted(out, key=lambda side: -sum(r.x1 - r.x0 for r in side))


def _margin(parts, page_ink, usual):
    """Where a narrow column at the side ends (x), or None. Numbers of lines and single letters are no column."""
    # on the left: most lines begin at the same place, but some boxes far before it
    wide = [r for r in parts if r.x1 - r.x0 > 1.5 * r.height]
    starts = sorted(r.x0 for r in wide if r.x1 - r.x0 > 4 * r.height)
    near = max(([s for s in starts if a <= s <= a + 0.8 * usual] for a in starts), key=len, default=[])
    if len(near) >= max(4, 0.4 * len(starts)):
        edge = float(np.median(near))
        if sum(r.x0 < edge - 1.4 * usual for r in wide) >= 2:
            return edge - 0.2 * usual
    # on the right (or a text that begins irregularly): hardly any ink between the two
    x0, x1 = min(r.x0 for r in parts), max(r.x1 for r in parts)
    top, bottom = int(max(0, min(r.left for r in parts) - usual)), int(max(r.left for r in parts) + usual)
    density = page_ink[top:bottom].mean(0)
    band = max(3, int(0.25 * usual))
    smooth = np.convolve(density, np.ones(band) / band, "same")
    best = None
    for a, b in ((0.1, 0.45), (0.55, 0.9)):
        area = np.arange(int(x0 + a * (x1 - x0)), min(len(smooth), int(x0 + b * (x1 - x0))))
        if not len(area):
            continue
        cut = int(area[smooth[area].argmin()])
        sides = [[r for r in parts if r.x1 <= cut + 0.4 * usual and r.x1 - r.x0 > 1.5 * r.height], [r for r in parts if r.x0 >= cut - 0.4 * usual and r.x1 - r.x0 > 1.5 * r.height]]
        narrow, broad = sides if a < 0.5 else sides[::-1]
        if len(narrow) >= 2 and len(broad) >= 4 and smooth[cut] < 0.35 * np.median(density[int(x0):int(x1)]) and (best is None or smooth[cut] < best[0]):
            best = smooth[cut], cut
    return None if best is None else best[1]


def _complete(page_rows, page_ink):
    """Add the lines that are missing between two others: the distance is a multiple of the usual one, and there is ink"""
    if len(page_rows) < 5:
        return page_rows
    y = [(r.left + r.right) / 2 for r in page_rows]
    steps = np.diff(y)
    usual, height = float(np.median(steps)), float(np.median([r.height for r in page_rows]))
    if usual < 0.4 * height:
        return page_rows

    def amount(r):
        columns_ = np.arange(max(0, int(r.x0)), min(page_ink.shape[1], int(r.x1)), 3)
        middle = np.array([r.middle(x) for x in columns_])
        return float(np.mean([page_ink[np.clip((middle + d * usual).astype(int), 0, len(page_ink) - 1), columns_].mean() for d in (-0.15, 0.0, 0.15)])) if len(columns_) else 0.0
    typical = float(np.median([amount(r) for r in page_rows]))
    out = [page_rows[0]]
    for before, after, step in zip(page_rows, page_rows[1:], steps):
        n = round(step / usual) - 1
        for k in range(1, n + 1) if step > 1.6 * usual and n <= 4 else ():
            f = k / (n + 1)
            wide = max((before, after), key=lambda r: r.x1 - r.x0)
            new = Row(min(before.x0, after.x0), max(before.x1, after.x1), before.middle(wide.x0) * (1 - f) + after.middle(wide.x0) * f, before.middle(wide.x1) * (1 - f) + after.middle(wide.x1) * f, height)
            if amount(new) > 0.4 * typical:
                out.append(new)
        out.append(after)
    return out


def rows(parts):
    """Boxes next to each other at the same height (a number in the margin and its line) become one row -> [Row] from top to bottom"""
    out = []
    for p in sorted(parts, key=lambda r: r.x0):
        close = [r for r in out if -0.5 * p.height < p.x0 - r.x1 < 3 * max(p.height, r.height)
                 and abs(r.middle(p.x0) - p.left) < 0.4 * max(p.height, r.height)]
        if not close:
            out.append(p)
            continue
        r = min(close, key=lambda r: abs(r.middle(p.x0) - p.left))
        a, b = r.x1 - r.x0, p.x1 - p.x0
        r.text, r.score = f"{r.text} {p.text}", (r.score * a + p.score * b) / max(1.0, a + b)
        # slope and height from the longer part
        r.left, r.right, r.height = (r.left, r.middle(r.x1) + (r.right - r.left) * b / max(1.0, a), r.height) if a >= b else (p.left - (p.right - p.left) * a / max(1.0, b), p.right, p.height)
        r.x1 = max(r.x1, p.x1)
    return sorted(out, key=lambda r: r.left + r.right)


def gutter(lines, width, height):
    """Two pages side by side: where to cut the image, or None. The model only reads single pages"""
    if width < 1.15 * height:
        return None
    spans = [(min(x for x, _ in q), max(x for x, _ in q)) for _, _, q in lines]
    best = min(range(int(0.35 * width), int(0.65 * width), 4), key=lambda x: (sum(a < x < b for a, b in spans), abs(x - width / 2)))
    left, right = sum(b <= best for _, b in spans), sum(a >= best for a, _ in spans)
    return best if left >= LINES_MIN and right >= LINES_MIN and sum(a < best < b for a, b in spans) <= 0.1 * len(spans) else None


def plain(text):
    return "".join(c for c in text.lower().replace("ſ", "s") if c.isalnum())


def similar(a, b):
    a, b = plain(a), plain(b)
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else 0.0


def _columns_of(texts, sides, inclined):
    """Which column does each line of text belong to? The model reads one after the other, not necessarily the text first. What counts is the length: lines in
    the margin are short, but the text also has short ones (headings, ends of paragraphs). inclined: how much in doubt speaks for the margin"""
    if len(sides) < 2 or not texts:
        return [0] * len(texts)
    broad, narrow = (float(np.median([r.x1 - r.x0 for r in s])) for s in sides)
    chars = np.array([max(1, len(t)) for t in texts], float)
    line = float(np.median(np.sort(chars)[-max(3, len(sides[0]) * 2 // 3):]))                   # letters in a full line of the text
    expected = line, max(4.0, 1.3 * line * narrow / broad)                                       # (the notes are written smaller)
    price = [[min(0.5, 0.5 * math.log(expected[0] / n)) if n < expected[0] else math.log(n / expected[0]),
              (min(0.5, 0.5 * math.log(expected[1] / n)) if n < expected[1] else 2 * math.log(n / expected[1])) - inclined] for n in chars]
    change, best, way = 1.5, list(price[0]), []
    for p in price[1:]:
        step = [min((best[k] + (change if k != j else 0), k) for k in (0, 1)) for j in (0, 1)]
        way.append([k for _, k in step])
        best = [step[j][0] + p[j] for j in (0, 1)]
    out = [int(best[1] < best[0])]
    for w in reversed(way):
        out.append(w[out[-1]])
    return out[::-1][:len(texts)]


def align(texts, page_rows):
    return _align(texts, page_rows)[0]


def _align(texts, page_rows):
    """(for each line of text its row or None, how badly they fit together). Both go from top to bottom: the length has to fit, and the text where PaddleOCR could read it. A line without a
    row is most likely where two rows are far apart."""
    n, m = len(texts), len(page_rows)
    if not n or not m:
        return [None] * n, n + 0.5 * m
    chars, widths = np.array([max(1, len(t)) for t in texts], float), np.array([r.x1 - r.x0 for r in page_rows], float)
    per_char = widths.sum() / chars.sum()
    alike = np.array([[similar(t, r.text) if r.score >= UNREADABLE and len(plain(r.text)) >= 2 else 0.4 for r in page_rows] for t in texts])
    skip_text, skip_row = 0.3 + 0.9 * np.minimum(1, chars / np.median(chars)), 0.1 + 0.9 * np.minimum(1, widths / np.median(widths))
    steps = np.diff([(r.left + r.right) / 2 for r in page_rows])
    room = np.concatenate([[1.0], np.where(steps > 1.6 * np.median(steps), 0.4, 1.0) if len(steps) else [], [1.0]])      # before each row and after the last one
    found = [None] * n
    for _ in range(2):
        match = np.minimum(1.5, np.abs(np.log(np.outer(chars, 1 / widths) * per_char))) - 1.5 * (alike - 0.4)
        cost = np.full((n + 1, m + 1), np.inf)
        cost[0] = np.concatenate([[0], np.cumsum(skip_row)])
        cost[:, 0] = np.concatenate([[0], np.cumsum(skip_text)]) * room[0]
        for i in range(1, n + 1):
            for j in range(1, m + 1):
                cost[i, j] = min(cost[i - 1, j - 1] + match[i - 1, j - 1], cost[i - 1, j] + skip_text[i - 1] * room[j], cost[i, j - 1] + skip_row[j - 1])
        found, i, j = [None] * n, n, m
        while i and j:
            if cost[i, j] == cost[i - 1, j - 1] + match[i - 1, j - 1]:
                i, j = i - 1, j - 1
                found[i] = j
            elif cost[i, j] == cost[i - 1, j] + skip_text[i - 1] * room[j]:
                i -= 1
            else:
                j -= 1
        pairs = [widths[j] / chars[i] for i, j in enumerate(found) if j is not None and chars[i] >= 10]
        if not pairs:
            break
        per_char = float(np.median(pairs))
    # a remark in the margin or a heading at the side comes earlier or later in the text than on the page: by its content
    free = set(range(m)) - set(found)
    for i in range(n):
        best = max(free, key=lambda j: alike[i, j], default=None) if found[i] is None else None
        if best is not None and alike[i, best] >= SAME:
            found[i] = best
            free.remove(best)
    return found, float(cost[n, m])


def ink(rgb):
    """Where there is writing (1) on the page (RGB), also on yellowed paper"""
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    return cv2.adaptiveThreshold(cv2.GaussianBlur(gray, (3, 3), 0), 1, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, max(31, gray.shape[1] // 40 | 1), 14)


def _letters(word):
    """Width of a word in letters: i, l, t are narrow, m and w wide"""
    return sum(0.55 if c in "iltfjrI.,;:'!|()[]„“”\"-" else 1.45 if c in "mwMW" else 1.0 for c in word)


def words_in_row(text, row, page_ink, height):
    """[(word, (x0, y0, x1, y1))]: the words between the gaps of the writing that fit their lengths best"""
    tokens = text.split()
    x0, x1 = max(0, int(row.x0)), min(page_ink.shape[1], math.ceil(row.x1))
    if not tokens or x1 - x0 < 4:
        return []
    columns = np.arange(x0, x1)
    middle = np.array([row.middle(x) for x in columns])
    top, bottom = (np.clip(middle + d * height, 0, page_ink.shape[0]).astype(int) for d in (-0.36, 0.36))
    band = np.cumsum(np.vstack([np.zeros((1, x1 - x0), np.int32), page_ink[:, x0:x1].astype(np.int32)]), axis=0)
    amount = band[bottom, columns - x0] - band[top, columns - x0]
    written = np.flatnonzero(amount > 1)
    if not len(written):
        written = np.array([0, x1 - x0 - 1])
    start, end = int(written[0]), int(written[-1]) + 1
    breaks = np.flatnonzero(np.diff(written) > max(2, 0.06 * height))
    gaps = [(int(written[k]) + 1, int(written[k + 1])) for k in breaks]           # (end of the writing before, start of the writing after it)
    letters = np.array([_letters(t) for t in tokens])
    per_letter = (end - start) / (letters.sum() + 0.8 * (len(tokens) - 1))
    spans = _between_gaps(letters * per_letter, gaps, start, end, height) or _evenly(letters, per_letter, start)
    return [(t, (x0 + a, row.middle(x0 + (a + b) / 2) - height / 2, x0 + b, row.middle(x0 + (a + b) / 2) + height / 2)) for t, (a, b) in zip(tokens, spans)]


def _evenly(letters, per_letter, start):
    out, x = [], start
    for n in letters:
        out.append((x, x + n * per_letter))
        x += (n + 0.8) * per_letter
    return out


def _between_gaps(widths, gaps, start, end, height):
    """[(start, end)] of the words, or None if there are fewer gaps than needed"""
    n, m = len(widths), len(gaps)
    if n == 1:
        return [(start, end)]
    if m < n - 1:
        return None
    before, after = np.array([g[0] for g in gaps], float), np.array([g[1] for g in gaps], float)
    wide = 0.8 * np.minimum(1, (after - before) / (0.4 * height))
    slack = 0.3 * widths + 0.35 * height
    cost, way = ((before - start - widths[0]) / slack[0]) ** 2 - wide, []
    for k in range(1, n - 1):
        width = before[None, :] - after[:, None]                                    # from gap (row) to gap (column)
        step = np.where(width > 0, cost[:, None] + ((width - widths[k]) / slack[k]) ** 2, np.inf)
        way.append(step.argmin(0))
        cost = step.min(0) - wide
    last = np.where(end > after, cost + ((end - after - widths[-1]) / slack[-1]) ** 2, np.inf)
    if not np.isfinite(last.min()):
        return None
    chosen = [int(last.argmin())]
    for w in reversed(way):
        chosen.append(int(w[chosen[-1]]))
    chosen.reverse()
    edges = [(start, None), *[(after[g], before[g]) for g in chosen]]
    return [(float(edges[k][0]), float(before[chosen[k]]) if k < n - 1 else float(end)) for k in range(n)]


def place(texts, sides, page_ink):
    """[(row or None, [(word, box), …])] for each line of text; sides: see columns"""
    out = [(None, [])] * len(texts)
    which = [0] * len(texts)
    if len(sides) > 1:                                          # the division after which the lines fit best on the whole
        divisions = {tuple(_columns_of(texts, sides, k)) for k in (0.0, 0.2, 0.4, 0.6, 0.8, 1.0, 1.3)}
        which = min(sorted(divisions), key=lambda w: sum(_align([t for t, k in zip(texts, w) if k == n], s)[1] for n, s in enumerate(sides)))
    for n, page_rows in enumerate(sides):
        mine = [i for i, side in enumerate(which) if side == n]
        for i, placed in zip(mine, _place([texts[i] for i in mine], page_rows, page_ink)):
            out[i] = placed
    return out


def _place(texts, page_rows, page_ink):
    """The lines of one column. A line without a row goes between its neighbours."""
    found = align(texts, page_rows)
    centres = [(r.left + r.right) / 2 for j, r in enumerate(page_rows) if j in found]
    distances = [b - a for a, b in zip(centres, centres[1:]) if b > a]
    usual = float(np.median([r.height for r in page_rows])) if page_rows else 40.0
    height = min(usual, 0.95 * float(np.median(distances))) if len(distances) >= 3 else usual
    out = []
    before = [max((k for k in range(i) if found[k] is not None), default=None) for i in range(len(texts))]
    after = [min((k for k in range(i + 1, len(texts)) if found[k] is not None), default=None) for i in range(len(texts))]
    for i, text in enumerate(texts):
        if found[i] is not None:
            row = page_rows[found[i]]
            out.append((row, words_in_row(text, row, page_ink, min(height, row.height) if row.height < 0.6 * height else height)))
            continue
        above, below = (page_rows[found[k]] if k is not None else None for k in (before[i], after[i]))
        if above is None and below is None:
            out.append((None, []))
            continue
        # several lines without a row stand below each other in the space that is there
        if above is not None and below is not None and below.left > above.left:
            y = above.left + (below.left - above.left) * (i - before[i]) / (after[i] - before[i])
        else:
            y = above.left + 0.9 * height * (i - before[i]) if above is not None else below.left - 0.9 * height * (after[i] - i)
        y = min(max(y, height / 2), len(page_ink) - height / 2)
        spread = _evenly([_letters(t) for t in text.split()], 0.45 * height, 0)
        long = spread[-1][1] if spread else 0
        row = next((r for r in (above, below) if r is not None and r.x1 - r.x0 >= 0.6 * long), None) or max((r for r in (above, below) if r is not None), key=lambda r: r.x1 - r.x0)
        width = page_ink.shape[1]
        x0, k = max(0, min(row.x0, width - long)), min(1.0, width / max(1, long))                 # (words beyond the edge of the page would be lost)
        out.append((None, [(t, (x0 + k * a, y - height / 2, x0 + k * b, y + height / 2)) for t, (a, b) in zip(text.split(), spread)]))
    return out
