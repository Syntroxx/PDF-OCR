"""The order in which the words of a page are written into its text layer.

Programs that copy or search text take the words in the order in which they stand in the page. The layout analysis of Tesseract's first
reading gives such an order, but it has gaps: words that only another reading has found have no place in it, and sometimes it reads
straight across two columns. So the words are put together to lines, lines that run across the gap between two columns are divided,
tables with several lines per cell are read cell by cell, and a line without a place of its own goes where a reader would look for it:
below the line above it in the same column.

Everything here works in reading coordinates: u runs along the line, v from line to line, whatever direction the text has on the page.
The distances are given in line heights."""
import bisect
import collections

SAME_ROW = 0.5                # share of the smaller height that two words of a line have in common
WORD_GAP = 1.8                # words of a line are at most this far apart; beyond that begins another column or cell
TALL = 2.5                    # formulas and handwritten blocks above that height are lines of their own
BLOCK_GAP = 1.6               # lines of a block are at most this far apart
COLUMN_GAP = 0.9              # the gap between two columns is at least this wide ...
COLUMN_LINES = 5              # ... and that many lines long
NARROW = 0.5                  # share of that width that is enough in single lines if the gap is three times as long
COLUMN_CHARS = 12             # columns of text have at least that many characters per line; less is a table or a list of labels
COLUMN_FILL = 0.55            # half of their lines fill at least this share of the width of the column
COLUMN_REACH = 12             # a line may end that far before the gap
RUNNING_TEXT = 0.15           # share of the lines that begin with a small letter on at least one side: with one line per cell hardly any do
TABLE_ROWS = 3                # a table has at least that many borders between its rows ...
CELL_LINES = 6                # ... and at most that many lines per cell on average
ROW_SPACE = 0.8               # white space between the rows of a table with several lines per cell
READ_ACROSS = 0.2             # share of those rows in which the first reading runs across the cells; with columns that it has kept apart nothing is to do
RULES = frozenset("|¦!Il1[](){}/\\.,;:'`´’‘\"“”„-–—_~°·•*")      # what is left of a vertical rule between two columns when it is read


class _Box:
    """Something on the page in reading coordinates"""
    __slots__ = ("u0", "v0", "u1", "v1", "uc", "vc")

    def place_at(self, u0, v0, u1, v1):
        self.u0, self.v0, self.u1, self.v1, self.uc, self.vc = u0, v0, u1, v1, (u0 + u1) / 2, (v0 + v1) / 2


class Item(_Box):
    """One word, or a formula or handwritten block whose words keep the order they came in"""
    __slots__ = ("words", "place", "line", "chars", "rule")

    def __init__(self, words, box, place):
        self.words, self.place, self.line, self.chars = words, place, None, sum(len(w.text) for w in words)
        self.rule = self.chars <= 2 and all(set(w.text) <= RULES for w in words)
        self.place_at(*box)


class Line(_Box):
    """Items side by side. place: position in the order of the first reading, None if it did not find the line"""
    __slots__ = ("items", "place")

    def __init__(self, items, place=None):
        self.place = place
        self.fill(items)

    def fill(self, items):
        self.items = sorted(items, key=lambda i: i.uc)
        middle = sorted(items, key=lambda i: i.vc)[len(items) // 2]        # the height of the line without high or low outliers
        level = [i for i in items if _common(i, middle) >= SAME_ROW] or items
        self.place_at(min(i.u0 for i in items), sorted(i.v0 for i in level)[len(level) // 2],
                      max(i.u1 for i in items), sorted(i.v1 for i in level)[len(level) // 2])


class _Neighbours:
    """Finds the items beside an item and those between two heights"""
    def __init__(self, items, height):
        self.items, self.height, self.rows, self.known = sorted(items, key=lambda i: i.vc), height, collections.defaultdict(list), {}
        self.heights = [i.vc for i in self.items]
        for i in items:
            for r in self._rows(i):
                self.rows[r].append(i)

    def _rows(self, i):
        return range(int(i.v0 // self.height), int(i.v1 // self.height) + 1)

    def beside(self, i, right):
        """The nearest item to the right (left) of i on the same line -> (distance, item) or None"""
        if (id(i), right) in self.known:
            return self.known[id(i), right]
        best = None
        for r in self._rows(i):
            for j in self.rows[r]:
                if j is i or (j.uc <= i.uc if right else j.uc >= i.uc):
                    continue
                d = j.u0 - i.u1 if right else i.u0 - j.u1
                if (best is None or d < best[0]) and d >= -0.5 * min(i.u1 - i.u0, j.u1 - j.u0, 2 * self.height) and _common(i, j) >= SAME_ROW:
                    best = d, j
        self.known[id(i), right] = best
        return best

    def between(self, v0, v1):
        return self.items[bisect.bisect_left(self.heights, v0):bisect.bisect_right(self.heights, v1)]


def _common(a, b):
    """Share of the smaller height that a and b have in common"""
    return (min(a.v1, b.v1) - max(a.v0, b.v0)) / max(min(a.v1 - a.v0, b.v1 - b.v0), 1e-3)


def _median(values, weights):
    pairs, half, total = sorted(zip(values, weights)), sum(weights) / 2, 0
    for value, weight in pairs:
        total += weight
        if total >= half:
            return value


def _box(w):
    return {0: (w.x0, w.y0, w.x1, w.y1), 90: (-w.y1, w.x0, -w.y0, w.x1),
            180: (-w.x1, -w.y1, -w.x0, -w.y0), 270: (w.y0, -w.x1, w.y1, -w.x0)}[w.rot]


def text_layer_order(words):
    """The words in the order for the text layer: first the main reading direction, then text that lies sideways (axis labels)"""
    flows = collections.defaultdict(list)
    for w in words:
        flows[w.rot].append(w)
    out = []
    for ws in sorted(flows.values(), key=lambda ws: -sum(len(w.text) for w in ws)):
        out += [w for line in _lines_in_order(ws) for item in line.items for w in item.words]
    return out


def _lines_in_order(words):
    items = _items(words)
    height = max(_median([i.v1 - i.v0 for i in items], [max(i.chars, 1) for i in items]), 0.5)
    _straighten(items, height)
    lines, loose = _first_reading(items, height)
    lines += _join_loose(lines, loose, height)
    gaps, cells = _column_gaps(lines, height)
    lines, gaps = _cell_by_cell(lines, gaps, cells, height)
    return _in_sequence([part for line in lines for part in _divide(line, gaps)], gaps, height)


# --------------------------------------------------------------------------------------------
# Words -> lines
# --------------------------------------------------------------------------------------------

def _items(words):
    """Words as items; the lines of a formula or of a handwritten block stay together"""
    blocks, out = collections.defaultdict(list), []
    for w in words:
        if isinstance(w.line, tuple) and len(w.line) == 3 and w.line[0] in ("F", "V"):
            blocks[w.line[:2]].append(w)
        else:
            out.append(Item([w], _box(w), w.order))
    for ws in blocks.values():
        ws = [w for _, w in sorted(enumerate(ws), key=lambda n: (n[1].line[2], n[0]))]
        u0, v0, u1, v1 = zip(*map(_box, ws))
        out.append(Item(ws, (min(u0), min(v0), max(u1), max(v1)), min((w.order for w in ws if w.order is not None), default=None)))
    return out


def _straighten(items, height):
    """Turns the coordinates so that the lines are level: on a page that lies askew the end of a long line is at the height of the next one"""
    rows, slopes = collections.defaultdict(list), []
    for i in items:
        if i.place is not None and len(i.words) == 1:
            rows[i.place[0]].append(i)
    for row in rows.values():
        a, b = min(row, key=lambda i: i.uc), max(row, key=lambda i: i.uc)
        if len(row) >= 4 and b.uc - a.uc >= 10 * height:
            slopes.append(((b.vc - a.vc) / (b.uc - a.uc), b.uc - a.uc))
    slope = _median(*zip(*slopes)) if slopes else 0
    if 0.002 <= abs(slope) <= 0.2:
        for i in items:
            du, dv = slope * i.vc, -slope * i.uc
            i.place_at(i.u0 + du, i.v0 + dv, i.u1 + du, i.v1 + dv)


def _first_reading(items, height):
    """-> (lines of the first reading, items that belong to none)"""
    rows, lines, loose = collections.defaultdict(list), [], []
    for i in items:
        if len(i.words) > 1 and i.v1 - i.v0 > TALL * height:
            i.line = Line([i])                             # a handwritten block of several lines must not interrupt the printed ones beside it
            lines.append(i.line)
        else:
            (loose if i.place is None else rows[i.place[0]]).append(i)
    for row in rows.values():
        row.sort(key=lambda i: i.uc)
        kept = []
        for k, i in enumerate(row):                       # an item that is level with neither neighbour came from another line
            near = row[max(0, k - 1):k] + row[k + 1:k + 2]
            (kept if not near or any(_common(i, j) >= 0.3 for j in near) else loose).append(i)
        if kept:
            lines.append(Line(kept, min(i.place for i in kept)))
            for i in kept:
                i.line = lines[-1]
    return lines, loose


def _join_loose(lines, loose, height):
    """Adds items without a line to the line next to which they stand; the rest forms lines of its own -> [new Line, …]"""
    page, links = _Neighbours([i for line in lines for i in line.items] + loose, height), []
    for i in loose:
        sides = [page.beside(i, right) for right in (False, True)]
        links += [(d, len(links) + k, i, j) for k, (d, j) in enumerate(filter(None, sides)) if d <= WORD_GAP * height]
        if all(sides) and sides[0][1].line is not None and sides[0][1].line is sides[1][1].line:
            links.append((WORD_GAP * height, len(links), i, sides[0][1]))     # a gap in a line of the first reading, however wide
    group = {id(i): [i] for i in loose}
    for *_, i, j in sorted(links, key=lambda k: k[:2]):
        a, b = group[id(i)], group.get(id(j))
        if b is None:                                      # j belongs to a line of the first reading
            if a[0].line is None:
                for k in a:
                    k.line = j.line
        elif a is not b and (a[0].line is None or b[0].line is None):
            line = a[0].line or b[0].line
            a += b
            for k in a:
                k.line, group[id(k)] = line, a
    added = collections.defaultdict(list)
    for i in loose:
        if i.line is not None:
            added[id(i.line)].append(i)
    for line in lines:
        if id(line) in added:
            line.fill(line.items + added[id(line)])
    return [Line(g) for g in {id(g): g for g in group.values()}.values() if g[0].line is None]


# --------------------------------------------------------------------------------------------
# Columns and tables
# --------------------------------------------------------------------------------------------

Gap = collections.namedtuple("Gap", "u0 u1 v0 v1 share")      # share: how much of COLUMN_GAP every line leaves free


def _column_gaps(lines, height):
    """Gaps between columns of text and between the cells of tables with several lines per cell -> ([Gap, …], [Gap, …])"""
    page, long = _Neighbours([i for line in lines for i in line.items if not i.rule], height), []
    for a in page.items:
        d, b = page.beside(a, True) or (0, None)
        if d < COLUMN_GAP * height:
            continue
        for share, least in ((1, 1), (NARROW, 3)):
            if not any(g.share == share and _through(g, a.u1, b.u0, a.vc) for g in long):
                gap = Gap(*_extend(page, a, b, share * COLUMN_GAP * height), share)
                if share < 1:
                    gap = _trim(page, gap)
                if gap.v1 - gap.v0 >= least * COLUMN_LINES * height:
                    long.append(gap)
    kinds = [_kind(page, g, long) for g in long]
    return [g for g, k in zip(long, kinds) if k == "columns"], [g for g, k in zip(long, kinds) if k == "cells"]


def _through(gap, u0, u1, v):
    """Does the gap run through the space u0…u1 at the height v?"""
    return u0 - 1e-6 <= gap.u0 and gap.u1 <= u1 + 1e-6 and gap.v0 <= v <= gap.v1


def _extend(page, a, b, least):
    """How far does the space between a and b go up and down before a word closes it? -> (u0, u1, v0, v1)"""
    u0, u1, start, ends = a.u1, b.u0, bisect.bisect_left(page.heights, a.vc), []
    for part, end in ((range(start - 1, -1, -1), page.items[0].v0), (range(start, len(page.items)), page.items[-1].v1)):
        for k in part:
            i = page.items[k]
            if i.u1 <= u0 or i.u0 >= u1:
                continue
            left, right = i.u0 - u0, u1 - i.u1             # what the word leaves of the space
            if max(left, right) < least:
                end = i.v1 if part.step < 0 else i.v0
                break
            u0, u1 = (u0, i.u0) if left >= right else (i.u1, u1)
        ends.append(end)
    return u0, u1, *ends


def _edge(page, gap, left):
    """The items next to the gap on one side of it -> [(item, distance to the item across the gap or None), …]"""
    out = []
    for i in page.between(gap.v0, gap.v1):
        if (i.u1 <= gap.u0 + 1e-6 if left else i.u0 >= gap.u1 - 1e-6):
            d, j = page.beside(i, left) or (None, None)
            if j is None or (j.u0 >= gap.u1 - 1e-6 if left else j.u1 <= gap.u0 + 1e-6):
                out.append((i, d))
    return out


def _trim(page, gap):
    """Takes back the ends of a narrow gap to where a line leaves the full width: an ordinary space between two words is no gap"""
    wide = [i for i, d in _edge(page, gap, True) if d is not None and d >= COLUMN_GAP * page.height]
    return gap._replace(v0=min((i.v0 for i in wide), default=0), v1=max((i.v1 for i in wide), default=0))


def _kind(page, gap, long):
    """What stands on both sides of the gap: "columns" of text, "cells" of a table with lines of text, or something else (None)?"""
    sides = []
    for left in (True, False):
        rows = []
        for i, _ in _edge(page, gap, left):
            u0, u1 = (i.u1, gap.u0) if left else (gap.u1, i.u0)
            if u1 - u0 > COLUMN_REACH * page.height or any(_through(g, u0, u1, i.vc) for g in long if g[:2] != gap[:2]):
                continue                                   # belongs behind another gap
            rows.append([i])
            while True:                                    # the rest of the line, away from the gap
                d, j = page.beside(i, not left) or (0, None)
                if j is None or d > WORD_GAP * page.height or any(_through(g, *((j.u1, i.u0) if left else (i.u1, j.u0)), i.vc) for g in long):
                    break
                rows[-1].append(j)
                i = j
        full = [max(i.u1 for i in r) - min(i.u0 for i in r) for r in rows if sum(i.chars for i in r) >= COLUMN_CHARS]
        if len(full) < COLUMN_LINES or len(full) < 0.6 * len(rows) or sorted(full)[len(full) // 2] < COLUMN_FILL * max(full):
            return None
        sides.append(rows)
    if not any(sum(min(r, key=lambda i: i.u0).words[0].text[:1].islower() for r in rows) >= RUNNING_TEXT * len(rows) for rows in sides):
        return None
    borders = _common_breaks(*sides, page.height)
    return "cells" if borders >= TABLE_ROWS and max(map(len, sides)) <= CELL_LINES * (borders + 1) else "columns"


def _common_breaks(left, right, height):
    """How often do paragraphs begin at the same height on both sides? The rows of a table do so in all its columns"""
    breaks = []
    for rows in (left, right):
        spans = sorted((min(i.v0 for i in r), max(i.v1 for i in r)) for r in rows)
        spaces = [(a[1], b[0]) for a, b in zip(spans, spans[1:])]
        usual = sorted(b - a for a, b in spaces)[len(spaces) // 2]
        breaks.append([(a, b) for a, b in spaces if b - a >= usual + 0.35 * height])
    both = sum(any(min(b, d) > max(a, c) for c, d in breaks[1]) for a, b in breaks[0])
    return both if both >= 0.6 * min(map(len, breaks)) else 0


def _divide(line, gaps):
    """The parts of a line between the gaps it runs across; the first one keeps the place"""
    cuts = [(g.u0 + g.u1) / 2 for g in gaps if g.v0 <= line.vc <= g.v1 and line.u0 < g.u0 + 1e-6 and line.u1 > g.u1 - 1e-6]
    parts = collections.defaultdict(list)
    for i in line.items:
        parts[sum(i.uc > c for c in cuts)].append(i)
    return [line] if len(parts) < 2 else [Line(parts[k], line.place if n == 0 else None) for n, k in enumerate(sorted(parts))]


def _cell_by_cell(lines, gaps, cells, height):
    """Tables with several lines per cell: row by row, and in a row one cell after the other -> (lines, gaps that are left)"""
    regions = []
    for g in sorted(cells, key=lambda g: g.v0):
        if regions and g.v0 < regions[-1][1]:
            regions[-1][1] = max(regions[-1][1], g.v1)
        else:
            regions.append([g.v0, g.v1])
    for v0, v1 in regions:
        bands, end = [], None                              # rows of the table: white runs across the whole width between them
        for line in sorted((k for k in lines if v0 <= k.vc <= v1), key=lambda k: k.v0):
            if end is None or line.v0 - end >= ROW_SPACE * height:
                bands.append([])
            bands[-1].append(line)
            end = line.v1 if end is None else max(end, line.v1)
        cuts = [g for g in cells + gaps if min(g.v1, v1) - max(g.v0, v0) >= 0.7 * (g.v1 - g.v0)]

        def column(box):
            return sum((g.u0 + g.u1) / 2 < box.uc for g in cuts)
        full = [band for band in bands if len({column(i) for line in band for i in line.items}) > 1]
        across = sum(any(line.place is not None and len({column(i) for i in line.items}) > 1 for line in band) for band in full)
        if len(full) <= TABLE_ROWS or len(full) < 0.7 * len(bands) or across < READ_ACROSS * len(full):
            # no such runs, or the first reading has already kept the columns apart: treated like columns of text
            gaps = gaps + [g for g in cells if v0 <= g.v0 <= v1]
            continue
        gaps = [g for g in gaps if g not in cuts]
        for band in bands:
            place = min((line.place for line in band if line.place is not None), default=None)
            if place is not None:
                gone = set(map(id, band))
                parts = [part for line in band for part in _divide(line, cuts)]
                for part in parts:
                    part.place = (*place, column(part), part.vc)
                lines = [line for line in lines if id(line) not in gone] + parts
    return lines, gaps


# --------------------------------------------------------------------------------------------
# Lines -> page
# --------------------------------------------------------------------------------------------

def _under(a, b, height):
    """Does b stand directly under a in the same column?"""
    return (b.vc - a.vc >= 0.5 * height and b.v0 - a.v1 <= BLOCK_GAP * height
            and min(a.u1, b.u1) - max(a.u0, b.u0) >= 0.3 * min(a.u1 - a.u0, b.u1 - b.u0))


def _begins_small(line):
    return line.items[0].words[0].text[:1].islower()


def _in_sequence(lines, gaps, height):
    """All lines in reading order: those of the first reading in its order, the others inserted"""
    seq = sorted((k for k in lines if k.place is not None), key=lambda k: k.place)
    _bring_back(seq, height)
    for block in _blocks([k for k in lines if k.place is None], seq, height):
        if _beside_rows(seq, block):
            for line in block:
                seq.insert(_in_row(seq, line), line)
            continue
        k, first = _position(seq, block, gaps, height), block[0]
        while k < len(seq) and seq[k].place is None and _common(seq[k], first) >= SAME_ROW and seq[k].u1 <= first.u0 + 1e-6:
            k += 1                                         # cells of a table row that were inserted just before: from left to right
        seq[k:k] = block
    return seq


def _in_row(seq, line):
    """Where in seq does a cell of a table belong?"""
    level = [k for k, a in enumerate(seq) if _common(a, line) >= SAME_ROW]
    left = [k for k in level if seq[k].uc < line.uc]
    if level:
        return max(left, key=lambda k: seq[k].u1) + 1 if left else min(level, key=lambda k: seq[k].u0)
    return min((k for k, a in enumerate(seq) if a.vc > line.vc), default=len(seq))


def _beside_rows(seq, block):
    """Are these the labels or numbers of a table column: short, and most of them level with a line that is no running text?"""
    rows = [r for r in (next((a for a in seq if _common(a, line) >= SAME_ROW), None) for line in block) if r is not None]
    return (len(block) > 1 and sum(i.chars for line in block for i in line.items) < COLUMN_CHARS * len(block)
            and len(rows) >= 0.66 * len(block) and sum(map(_begins_small, rows)) < RUNNING_TEXT * len(rows))


def _bring_back(seq, height):
    """Lines of the first reading that ended up elsewhere, although they stand between two lines that follow each other"""
    for line in list(seq):
        k = seq.index(line)
        if k and _under(seq[k - 1], line, height) or k + 1 < len(seq) and _under(line, seq[k + 1], height):
            continue
        for a, b in zip(seq, seq[1:]):
            if a.vc < line.vc < b.vc and line is not a and line is not b and _under(a, line, height) and _under(line, b, height):
                seq.remove(line)
                seq.insert(seq.index(b), line)
                break


def _blocks(lines, seq, height):
    """Lines without a place that stand below each other, with none of seq in between"""
    blocks = []
    for line in sorted(lines, key=lambda k: (k.vc, k.u0)):
        over = [b for b in blocks if _under(b[-1], line, height)
                and not any(b[-1].vc < k.vc < line.vc and _under(b[-1], k, height) and _under(k, line, height) for k in seq)]
        if over:
            max(over, key=lambda b: b[-1].v1).append(line)
        else:
            blocks.append([line])
    return blocks


def _position(seq, block, gaps, height):
    """Where in seq does the block belong?"""
    first, last = block[0], block[-1]
    level = [k for k, a in enumerate(seq) if _common(a, first) >= SAME_ROW]
    if not level and sum(i.chars for line in block for i in line.items) <= 2 and first.v1 - first.v0 < 0.6 * height:
        return len(seq)                                    # a speck between two lines must not interrupt a sentence
    gap = max((g for g in gaps if g.v0 <= first.vc <= g.v1 and first.u0 >= g.u1 - 1e-6), key=lambda g: g.u1, default=None)
    before = [k for k, a in enumerate(seq) if gap.v0 <= a.vc <= gap.v1 and a.u1 <= gap.u0 + 1e-6] if gap else []

    def own(line):                                         # in the same column, not a heading across both
        return not before or line.u0 >= gap.u0 - 1e-6
    above = [k for k, a in enumerate(seq) if _under(a, first, height) and own(a)]
    if above:
        k = max(above, key=lambda k: seq[k].v1)
        if k + 1 < len(seq) and _common(seq[k], seq[k + 1]) >= SAME_ROW and seq[k + 1].u0 >= seq[k].u1 - 1e-6:       # there the page is read row by row
            row = [j for j, b in enumerate(seq) if _common(first, b) >= SAME_ROW and b.u0 >= first.u1 - 1e-6]
            if row:
                return min(row)
            while k + 1 < len(seq) and _common(seq[k], seq[k + 1]) >= SAME_ROW:
                k += 1
        elif k + 1 < len(seq) and _common(first, seq[k + 1]) >= SAME_ROW and seq[k + 1].u1 <= first.u0 + 1e-6 and _under(seq[k], seq[k + 1], height):
            k += 1                                         # the last cell of the next row
        return k + 1
    below = [k for k, b in enumerate(seq) if _under(last, b, height) and own(b)]
    if below:
        k = min(below, key=lambda k: seq[k].v0)
        own_row = k and _common(last, seq[k - 1]) >= SAME_ROW and seq[k - 1].u0 >= last.u1 - 1e-6 and _under(seq[k - 1], seq[k], height)
        return k - 1 if own_row else k                     # (the first cell of the row above)
    if before:                                             # first line of the right column: after the last line of the left one
        return max(before) + 1
    left = [k for k in level if seq[k].u1 <= first.uc]
    if left:                                               # beside another block: after its end, not into the middle of a sentence
        k = max(left, key=lambda k: seq[k].u1)
        single = len(block) == 1 and first.v1 - first.v0 <= TALL * height
        if single and not (k + 1 < len(seq) and _under(seq[k], seq[k + 1], height) and _begins_small(seq[k + 1])):
            return k + 1                                   # (a single line beside a heading or a label belongs to it)
        while k + 1 < len(seq) and _under(seq[k], seq[k + 1], height):
            k += 1
        return k + 1
    if level:
        k = min(level, key=lambda k: seq[k].u0)
        while k and _under(seq[k - 1], seq[k], height):
            k -= 1
        return k
    return min((k for k, a in enumerate(seq) if a.v0 >= last.v1 - 1e-6), default=len(seq))
