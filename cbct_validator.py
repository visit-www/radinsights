"""
Deterministic CBCT report validator — the rule-checkable half of the
CBCT "error-detection net".

Design principle: catch CLASSES of error from a generic model of the
dentition, never per-error patches. Everything here is derived from:
  * a dental coordinate model (jaw, side, position along the arch,
    permanent 1-8 / deciduous A-E, midline), and
  * small closed reference tables (structure -> jaw, classification
    systems).
So any tooth-to-tooth direction claim, any structure placed in the wrong
jaw, any quadrant/side mismatch with the clinical question, any tooth
called absent and then described, and any classification label that
contradicts its own pattern is checked — not just the examples that
prompted the rule.

The validator NEVER guesses which reading the trainee meant. When a
statement is internally impossible it (a) raises a visible soft warning
and (b) where the phrase survives in the final report, turns it into an
options fill-in offering each plausible correction plus the original
wording, so the trainee decides.

Pure Python, no app imports — unit-testable in isolation.
"""
import re

# ---------------------------------------------------------------------------
# Dental coordinate model
# ---------------------------------------------------------------------------

_DECIDUOUS_POS = {'A': 1, 'B': 2, 'C': 3, 'D': 4, 'E': 5}
_POS_DECIDUOUS = {v: k for k, v in _DECIDUOUS_POS.items()}

# UR4, UR 4, LLE (deciduous letters only without a space, to avoid prose).
_TOOTH_RE = re.compile(r'\b(UR|UL|LR|LL)(?:\s?([1-8])|([A-E]))\b', re.IGNORECASE)


class Tooth:
    __slots__ = ('quad', 'pos', 'deciduous', 'start', 'end', 'text')

    def __init__(self, quad, pos, deciduous, start=-1, end=-1, text=''):
        self.quad = quad.upper()
        self.pos = pos
        self.deciduous = deciduous
        self.start = start
        self.end = end
        self.text = text

    @property
    def jaw(self):
        return 'upper' if self.quad[0] == 'U' else 'lower'

    @property
    def side(self):
        return 'right' if self.quad[1] == 'R' else 'left'

    @property
    def label(self):
        return self.quad + (_POS_DECIDUOUS[self.pos] if self.deciduous else str(self.pos))

    def key(self):
        return (self.quad, self.pos, self.deciduous)


def find_teeth(text):
    out = []
    for m in _TOOTH_RE.finditer(text or ''):
        quad = m.group(1)
        if m.group(2):
            out.append(Tooth(quad, int(m.group(2)), False, m.start(), m.end(), m.group(0)))
        else:
            out.append(Tooth(quad, _DECIDUOUS_POS[m.group(3).upper()], True,
                             m.start(), m.end(), m.group(0)))
    return out


def relation(a, b):
    """Where does tooth B lie relative to tooth A along the arch?

    Returns 'mesial', 'distal', 'same', or 'cross-jaw'.
    Mesial = towards the midline, continuing across it.
    """
    if a.jaw != b.jaw:
        return 'cross-jaw'
    if a.side != b.side:
        return 'mesial'
    if b.pos < a.pos:
        return 'mesial'
    if b.pos > a.pos:
        return 'distal'
    return 'same'


def neighbour(a, direction):
    """Adjacent tooth of the same dentition in the given direction, or None."""
    max_pos = 5 if a.deciduous else 8
    if direction == 'mesial':
        if a.pos > 1:
            return Tooth(a.quad, a.pos - 1, a.deciduous)
        other = a.quad[0] + ('L' if a.side == 'right' else 'R')
        return Tooth(other, 1, a.deciduous)
    if a.pos < max_pos:
        return Tooth(a.quad, a.pos + 1, a.deciduous)
    return None


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def split_sentences(text):
    parts = re.split(r'(?<=[.!?;])\s+(?=[A-Z\[(])|\n+', text or '')
    return [p.strip() for p in parts if p and p.strip()]


_DIR_WORD = r'(mesial|distal|anterior|posterior)(ly)?'
_SWAP = {'mesial': 'distal', 'distal': 'mesial', 'anterior': 'posterior', 'posterior': 'anterior'}
_CANON = {'mesial': 'mesial', 'distal': 'distal', 'anterior': 'mesial', 'posterior': 'distal'}

_TOOTH_PAT = r'(?:UR|UL|LR|LL)(?:\s?[1-8]|[A-E])\b'

# "<from A> ... mesially towards B"  => claim: B lies <dir> of A
_TOWARDS_RE = re.compile(
    r'\b' + _DIR_WORD + r'\b(?:[^.;]{0,25}?)\b(?:towards?|into|reaching|to reach|as far as|up to|extending to)\s+'
    r'(?:the\s+)?(?:region\s+of\s+(?:the\s+)?)?(' + _TOOTH_PAT + ')',
    re.IGNORECASE)
# "A lies mesial to B" => claim: A lies <dir> of B
_RELATIVE_RE = re.compile(
    r'\b' + _DIR_WORD + r'\s+(?:to|of)\s+(?:the\s+)?(' + _TOOTH_PAT + ')',
    re.IGNORECASE)

# Clause breakers between subject tooth and a relational direction word.
_CLAUSE_BREAK = re.compile(r'[,;:]|\b(?:and|but|while|whereas|which|whilst)\b', re.IGNORECASE)


def _match_case(word, template):
    if template.isupper():
        return word.upper()
    if template[:1].isupper():
        return word[:1].upper() + word[1:]
    return word


def _swap_dir_in_span(span, dir_word):
    swapped = _SWAP[dir_word.lower()]
    return re.sub(r'\b' + dir_word + r'(?=ly\b|\b)', _match_case(swapped, dir_word), span, count=1)


def _replace_tooth_in_span(span, old_tooth_text, new_label):
    idx = span.rfind(old_tooth_text)
    if idx < 0:
        return None
    return span[:idx] + new_label + span[idx + len(old_tooth_text):]


# ---------------------------------------------------------------------------
# Check 1 — spatial direction vs tooth numbering
# ---------------------------------------------------------------------------

def check_directions(text):
    """Return a list of direction issues found in text."""
    issues = []
    for sent in split_sentences(text):
        teeth = find_teeth(sent)
        if len(teeth) < 2:
            continue
        for regex, kind in ((_TOWARDS_RE, 'towards'), (_RELATIVE_RE, 'relative')):
            for m in regex.finditer(sent):
                dir_word = m.group(1)
                canon = _CANON[dir_word.lower()]
                target = next((t for t in teeth if t.start == m.start(3)), None)
                if target is None:
                    continue
                before = [t for t in teeth if t.end <= m.start()]
                if not before:
                    continue
                subject = before[-1]
                if subject.key() == target.key():
                    continue
                if kind == 'relative' and _CLAUSE_BREAK.search(sent[subject.end:m.start()]):
                    continue  # subject belongs to another clause — not a claim about it
                rel = relation(subject, target)
                # anterior/posterior only meaningful within one quadrant
                if dir_word.lower() in ('anterior', 'posterior') and subject.quad != target.quad:
                    continue
                if rel == 'same':
                    continue
                span = m.group(0)
                if rel == 'cross-jaw':
                    issues.append({
                        'class': 'direction', 'sentence': sent, 'span': span,
                        'message': (f"Direction check: '{span}' relates {subject.label} to "
                                    f"{target.label}, which is in the other jaw — mesial/distal "
                                    f"describe position along one arch. Check the tooth or the term."),
                        'options': [],
                    })
                    continue
                # 'towards': claim is target lies <canon> of subject.
                # 'relative': claim is subject lies <canon> of target, i.e. target lies opposite.
                claimed = canon if kind == 'towards' else _SWAP[canon]
                if rel == claimed:
                    continue
                opt_swap = _swap_dir_in_span(span, dir_word)
                nb = neighbour(subject, canon if kind == 'towards' else _SWAP[canon])
                opt_tooth = _replace_tooth_in_span(span, m.group(3), nb.label) if nb else None
                options = [o for o in (opt_swap, opt_tooth) if o and o != span]
                actual = 'mesial' if rel == 'mesial' else 'distal'
                issues.append({
                    'class': 'direction', 'sentence': sent, 'span': span,
                    'message': (f"Direction check: '{span}' — {target.label} lies {actual} to "
                                f"{subject.label} (mesial = towards the midline). "
                                f"Either the direction or the tooth is wrong."),
                    'options': options,
                    'subject': subject.label, 'target': target.label,
                })
    return issues


# ---------------------------------------------------------------------------
# Check 2 — structure placed in the wrong jaw
# ---------------------------------------------------------------------------

_UPPER_ONLY = re.compile(
    r'\b(maxillary sinus|antrum|antral|sinus floor|nasal floor|nasal cavity|nasopalatine|'
    r'tuberosity|palatal(?:ly)?|palate)\b', re.IGNORECASE)
_LOWER_ONLY = re.compile(
    r'\b(ID canal|ID nerve canal|IDC|IDNC|IDN|inferior dental|inferior alveolar|mandibular canal|'
    r'mental foramen|mental nerve|genial tubercles?|lingual foramen|submandibular fossa|'
    r'lingual(?:ly)?)\b', re.IGNORECASE)


def check_structure_jaw(text):
    issues = []
    # A sentence that names no tooth inherits the jaw of the whole text, but only
    # when every tooth in the text is in one jaw (e.g. a lower-only scan whose
    # 'rest normal' expansion mentions the antral floor).
    text_jaws = {t.jaw for t in find_teeth(text)}
    for sent in split_sentences(text):
        teeth = find_teeth(sent)
        jaws = {t.jaw for t in teeth}
        if not teeth and len(text_jaws) == 1:
            jaws = set(text_jaws)
        if len(jaws) != 1:
            continue
        jaw = next(iter(jaws))
        wrong = _LOWER_ONLY if jaw == 'upper' else _UPPER_ONLY
        for m in wrong.finditer(sent):
            term = m.group(1)
            labels = ', '.join(sorted({t.label for t in teeth})) or f'a {jaw}-jaw-only scan'
            if term.lower().startswith('lingual'):
                msg = (f"Anatomy check: '{term}' used with upper teeth ({labels}) — the inner "
                       f"aspect of the maxilla is usually described as palatal. Check.")
            elif term.lower().startswith('palat'):
                msg = (f"Anatomy check: '{term}' used with lower teeth ({labels}) — the mandible "
                       f"has no palatal aspect; did you mean lingual?")
            else:
                other = 'maxillary' if jaw == 'lower' else 'mandibular'
                msg = (f"Anatomy check: '{term}' is a {other} structure, but this sentence refers "
                       f"only to {jaw} teeth ({labels}). Check the tooth or the structure.")
            issues.append({'class': 'anatomy', 'sentence': sent, 'span': term,
                           'message': msg, 'options': []})
            break  # one anatomy flag per sentence is enough
    return issues


# ---------------------------------------------------------------------------
# Check 3 — tooth stated absent, then described as present
# ---------------------------------------------------------------------------

_TOOTH_LIST = r'((?:' + _TOOTH_PAT + r'(?:\s*(?:,|and|&)\s*(?:the\s+)?)?)+)'
_ABSENT_AFTER = re.compile(_TOOTH_LIST + r'\s+(?:is|are)\s+(?:considered\s+|also\s+)?(?:absent|missing)', re.IGNORECASE)
_ABSENT_BEFORE = re.compile(r'\babsen(?:t|ce)\s+of\s+(?:the\s+)?' + _TOOTH_LIST, re.IGNORECASE)
# Words anywhere near the mention that mean "this is about the gap, not a tooth".
_ABSENT_CONTEXT = re.compile(
    r'\b(absent|absence|missing|edentulous|extract\w*|implant|healed|infill|pontic|'
    r'root\s+fragment|retained\s+root|residual\s+root|root\s+remnant|'
    r'replacement|not (?:within|in|included)|field[- ]of[- ]view|FOV)\b',
    re.IGNORECASE)
# Site nouns count only when directly attached to the tooth ("the LR4 site",
# "socket of LR4") — otherwise "PDL space" etc. would hide a real error.
_SITE_AFTER = re.compile(r'^\s*(?:site|space|socket|region|ridge|gap|area)\b', re.IGNORECASE)
_SITE_BEFORE = re.compile(r'\b(?:site|space|socket|region|ridge|gap|area)\s+(?:of\s+)?(?:the\s+)?$',
                          re.IGNORECASE)


def check_absent_then_described(text):
    absent = {}
    sentences = split_sentences(text)
    for i, sent in enumerate(sentences):
        for rx in (_ABSENT_AFTER, _ABSENT_BEFORE):
            for m in rx.finditer(sent):
                for t in find_teeth(m.group(1)):
                    absent.setdefault(t.key(), (t.label, i))
    issues = []
    for key, (label, idx) in absent.items():
        for j, sent in enumerate(sentences):
            if j == idx:
                continue
            for t in find_teeth(sent):
                if t.key() != key:
                    continue
                # A tooth named inside a [placeholder label] is not a description.
                if not _outside_brackets(sent, t.start):
                    continue
                # Text right around the mention — skip if it is about the site/space.
                window = sent[max(0, t.start - 30):t.end + 30]
                if _ABSENT_CONTEXT.search(window):
                    continue
                if _SITE_AFTER.match(sent[t.end:]) or _SITE_BEFORE.search(sent[:t.start]):
                    continue
                issues.append({
                    'class': 'identity', 'sentence': sent, 'span': t.text,
                    'message': (f"Consistency check: {label} is stated to be absent, but a later "
                                f"sentence describes it: \"{sent[:140]}\". Check the tooth number."),
                    'options': [],
                })
                break
    return issues


# ---------------------------------------------------------------------------
# Check 4 — clinical question tooth vs report (side / jaw mix-up)
# ---------------------------------------------------------------------------

_RANGE_RE = re.compile(r'(' + _TOOTH_PAT + r')\s*(?:-|–|to)\s*(' + _TOOTH_PAT + r'|[1-8]\b)', re.IGNORECASE)


def _covered_by_range(text, tooth):
    for m in _RANGE_RE.finditer(text or ''):
        a = find_teeth(m.group(1))[0]
        b_teeth = find_teeth(m.group(2))
        b = b_teeth[0] if b_teeth else Tooth(a.quad, int(m.group(2)), False)
        if a.jaw != tooth.jaw or b.jaw != a.jaw:
            continue
        xa = a.pos * (-1 if a.side == 'right' else 1)
        xb = b.pos * (-1 if b.side == 'right' else 1)
        xt = tooth.pos * (-1 if tooth.side == 'right' else 1)
        if min(xa, xb) <= xt <= max(xa, xb):
            return True
    return False


_FDI_QUAD = {'1': 'UR', '2': 'UL', '3': 'LL', '4': 'LR', '5': 'UR', '6': 'UL', '7': 'LL', '8': 'LR'}
_FDI_RE = re.compile(
    r'(?<![\w.,/:-])([1-4][1-8]|[5-8][1-5])(?![\w.,/:-])'
    r'(?!\s*(?:mm|cm|x\b|×|%|years?|yrs?|y/?o|days?|weeks?|wks?|months?|hours?|hrs?|degrees?|°))',
    re.IGNORECASE)
_DENTAL_CQ_WORD = re.compile(r'\b(?:tooth|teeth|molar|premolar|canine|incisor|wisdom|removal|remove|'
                             r'extract\w*|implant|canal|rct|root|impact\w*|unerupted|ectopic|'
                             r'position|idc|id canal|relation\w*|resorption|cyst|lesion|apex|'
                             r'apical|endo\w*|mb2|fracture|crack)\b', re.IGNORECASE)
_WORD_TOOTH = [
    (r'third molars?|wisdom(?: tooth| teeth)?|eights?', 8), (r'second molars?', 7),
    (r'first molars?', 6), (r'second premolars?', 5), (r'first premolars?', 4),
    (r'canines?|eye ?tooth', 3), (r'lateral incisors?', 2), (r'central incisors?', 1),
]
_JAW_WORDS = r'(upper|lower|maxillary|mandibular)'
_SIDE_WORDS = r'(right|left)'


def _question_house_labels(clinical_question):
    """House-notation labels for teeth named in the clinical question in FDI
    ('48', '53') or in words ('lower left wisdom tooth'). The question only:
    the report itself is already in house notation."""
    cq = clinical_question or ''
    labels = []
    if _DENTAL_CQ_WORD.search(cq):
        for m in _FDI_RE.finditer(cq):
            q, n = m.group(1)[0], int(m.group(1)[1])
            labels.append(_FDI_QUAD[q] + (str(n) if q in '1234' else 'ABCDE'[n - 1]))
    for rx, pos in _WORD_TOOTH:
        for m in re.finditer(r'\b(?:' + _JAW_WORDS + r'\s+' + _SIDE_WORDS + r'|' + _SIDE_WORDS + r'\s+'
                             + _JAW_WORDS + r')\s+(?:' + rx + r')\b', cq, re.IGNORECASE):
            jaw = (m.group(1) or m.group(4)).lower()
            side = (m.group(2) or m.group(3)).lower()
            labels.append(('U' if jaw in ('upper', 'maxillary') else 'L')
                          + ('R' if side == 'right' else 'L') + str(pos))
    return labels


def check_question_laterality(clinical_question, report_text):
    extra = _question_house_labels(clinical_question)
    if extra:
        clinical_question = (clinical_question or '') + '\n' + ' '.join(extra)
    q_teeth = {t.key(): t for t in find_teeth(clinical_question)}
    if not q_teeth:
        return []
    r_teeth = {t.key(): t for t in find_teeth(report_text)}
    issues = []
    for key, qt in q_teeth.items():
        if key in r_teeth or _covered_by_range(report_text, qt):
            continue
        mirrors = []
        for mk in ((qt.quad[0] + ('L' if qt.side == 'right' else 'R'), qt.pos, qt.deciduous),
                   (('L' if qt.jaw == 'upper' else 'U') + qt.quad[1], qt.pos, qt.deciduous)):
            if mk in r_teeth:
                mirrors.append(r_teeth[mk].label)
        if mirrors:
            issues.append({
                'class': 'laterality', 'sentence': '', 'span': qt.label,
                'message': (f"Laterality check: the clinical question asks about {qt.label}, but the "
                            f"report describes {', '.join(mirrors)} and never {qt.label}. "
                            f"Check side/jaw."),
                'options': [],
            })
    return issues


# ---------------------------------------------------------------------------
# Check 5 — classification label contradicts its own pattern (closed tables)
# ---------------------------------------------------------------------------

VERTUCCI = {
    '1-1': 1, '2-1': 2, '1-2-1': 3, '2-2': 4, '1-2': 5, '2-1-2': 6, '1-2-1-2': 7, '3-3': 8,
}
_ROMAN = {'I': 1, 'II': 2, 'III': 3, 'IV': 4, 'V': 5, 'VI': 6, 'VII': 7, 'VIII': 8}
_INT_ROMAN = {v: k for k, v in _ROMAN.items()}
_CONFIG_RE = re.compile(r'(?<![\d.])([1-3](?:\s*[-–]\s*[1-3]){1,3})(?![\d.]|\s*mm)')
_TYPE_RE = re.compile(r'\btype\s+(VIII|VII|VI|IV|V|III|II|I|[1-8])\b', re.IGNORECASE)


def check_vertucci(text):
    issues = []
    for sent in split_sentences(text):
        low = sent.lower()
        if 'vertucci' not in low and not ('canal' in low and 'type' in low):
            continue
        configs = [m for m in _CONFIG_RE.finditer(sent)]
        types = [m for m in _TYPE_RE.finditer(sent)]
        if len(configs) != 1 or len(types) != 1:
            continue
        cfg = re.sub(r'\s*[-–]\s*', '-', configs[0].group(1))
        expected = VERTUCCI.get(cfg)
        if expected is None:
            continue
        raw = types[0].group(1)
        stated = _ROMAN.get(raw.upper()) if not raw.isdigit() else int(raw)
        if stated == expected:
            continue
        good = _INT_ROMAN[expected] if not raw.isdigit() else str(expected)
        tm = types[0]
        fixed_sentence = sent[:tm.start(1)] + good + sent[tm.end(1):]
        issues.append({
            'class': 'classification', 'sentence': sent, 'span': sent,
            'fixed_sentence': fixed_sentence,
            'message': (f"Classification check: a {cfg} canal configuration is Vertucci type "
                        f"{_INT_ROMAN[expected]}, not type {raw}."),
            'options': [],
        })
    return issues


# ---------------------------------------------------------------------------
# Check 6 — measurement form
# ---------------------------------------------------------------------------

_DIMS_AXES_RE = re.compile(
    r'(\d+(?:\.\d+)?(?:\s*[x×]\s*\d+(?:\.\d+)?)*)\s*mm\s*\(\s*([A-Za-z]{2}(?:\s*[x×]\s*[A-Za-z]{2})*)\s*\)')
_PLACEHOLDER_RE = re.compile(r'\[[^\[\]\n]*\]')


def _digit_measure_placeholders(text):
    """Placeholders holding a millimetre value. Tooth labels (UL2, LR8) and
    words containing 'mm' (summary, comment) are not measurements."""
    out = []
    for m in _PLACEHOLDER_RE.finditer(text or ''):
        inner = re.sub(_TOOTH_PAT, ' ', m.group(0), flags=re.IGNORECASE)
        # A standalone number only: canal / root labels such as MB1, MB2, DB
        # carry a digit but are not values (same rule as blank_placeholder_numbers).
        if re.search(r'\bmm\b', inner) and _PH_NUMBER.search(inner):
            out.append(m)
    return out


_PH_NUMBER = re.compile(r'(?<![A-Za-z\d.])\d+(?:\.\d+)?(?![\d.])')


_OPT_BLANK = re.compile(
    r'\s*,?\s*(?:measuring|of|approximately|at)?\s*(?:\[\s*)?_{2,}\s*(?:mm|cm)?(?:\s*\])?'
    r'(?:\s+in\s+(?:length|depth|width|height|diameter))?', re.IGNORECASE)


def clean_option_blanks(fill_ins):
    """An option is inserted verbatim with one click, so a '__' blank inside it would land in
    the report with no chip left to fill it. Strip the blank (and its 'measuring ... mm'
    wrapper) so the option is a complete phrase; the hint already says to type a number."""
    for fi in fill_ins:
        if not isinstance(fi, dict) or not isinstance(fi.get('options'), list):
            continue
        cleaned = []
        for opt in fi['options']:
            if isinstance(opt, str) and '__' in opt:
                opt = _OPT_BLANK.sub('', opt)
                opt = re.sub(r'\s+([.,;])', r'\1', re.sub(r'\s{2,}', ' ', opt)).strip()
                opt = re.sub(r'\s+(?:and\s+)?(?:measures|measuring|is)([.,;]?)$', r'\1', opt)
            if opt and opt not in cleaned:
                cleaned.append(opt)
        fi['options'] = cleaned
    return fill_ins


def blank_placeholder_numbers(report, fill_ins):
    """A measurement placeholder is for the trainee to measure: any number the
    AI put inside one becomes '__' (tooth labels such as LR8 are untouched).
    Fixes the text and the matching chip in place, whichever model wrote it."""
    for m in reversed(_digit_measure_placeholders(report)):
        old = m.group(0)
        teeth = [t.span() for t in re.finditer(_TOOTH_PAT, old, flags=re.IGNORECASE)]
        new = _PH_NUMBER.sub(
            lambda n: n.group(0) if any(a <= n.start() < b for a, b in teeth) else '__', old)
        if new == old:
            continue
        report = report[:m.start()] + new + report[m.end():]
        for fi in fill_ins:
            if isinstance(fi, dict) and fi.get('placeholder') == old:
                fi['placeholder'] = new
    return report


def check_measurements(text, is_output=False):
    issues = []
    for m in _DIMS_AXES_RE.finditer(text or ''):
        n_vals = len(re.findall(r'\d+(?:\.\d+)?', m.group(1)))
        n_axes = len(re.findall(r'[A-Za-z]{2}', m.group(2)))
        if n_vals != n_axes:
            issues.append({
                'class': 'measurement', 'sentence': m.group(0), 'span': m.group(0),
                'message': (f"Measurement check: '{m.group(0)}' gives {n_vals} value(s) but "
                            f"{n_axes} axis label(s)."),
                'options': [],
            })
    if is_output:
        for m in _digit_measure_placeholders(text):
            issues.append({
                'class': 'measurement', 'sentence': m.group(0), 'span': m.group(0),
                'message': (f"Measurement check: the placeholder '{m.group(0)}' contains a number "
                            f"that was not in your draft — measure it yourself."),
                'options': [],
            })
    return issues


# ---------------------------------------------------------------------------
# Check 7 — implant planning (active only for implant cases)
#
#   7a  site-facing direction: a finding on a neighbouring tooth's surface
#       that does not face the edentulous site            -> 'direction' chip
#   7b  measurement plausibility: labelled mm values outside a plausible
#       range, or a decimal slip (e.g. 103 mm)            -> 'consistency' chip
#   7c  arithmetic across the report: foramen distances vs MD space
#       (soft warning); ridge width vs implant diameter, length vs height
#       to the canal, foramen within the site             -> advisories
#
# Advisory issues carry 'advisory': True and no chip. apply_validation sends
# them to parsed['insights']['must_check'] (the "check before signing" list)
# and parsed['validator_advisories'] — never into report_text.
# Numbers are never edited or invented: a chip offers the trainee's value and
# a digit-free re-measure blank.
# ---------------------------------------------------------------------------

try:  # one implant trigger shared with the framework selector (pure module)
    from cbct_frameworks import _TRIGGERS as _FW_TRIGGERS
    _IMPLANT_CQ = re.compile(_FW_TRIGGERS['implant'], re.IGNORECASE)
except Exception:  # pragma: no cover - fallback mirrors cbct_frameworks
    _IMPLANT_CQ = re.compile(r'\b(implants?|ridge|bone (?:height|width|volume)|graft\w*|augment\w*|'
                             r'edentulous|socket)\b', re.IGNORECASE)
# In report text 'socket'/'ridge' also appear in extraction reports, so the
# text alone must carry a stronger implant-planning signal.
_IMPLANT_TEXT = re.compile(
    r'\b(?:implants?|edentulous|bone\s+available|available\s+bone|'
    r'mesio-?\s?distal\s+(?:space|span|gap|extent\s+of\s+(?:the\s+)?(?:available\s+)?bone)|'
    r'bucco-?\s?(?:lingual|palatal)\s+(?:width|dimension)\s+(?:at|of)\s+(?:the\s+)?(?:alveolar\s+)?(?:crest|ridge))\b',
    re.IGNORECASE)


def is_implant_context(text, clinical_question=''):
    return bool(_IMPLANT_CQ.search(clinical_question or '') or _IMPLANT_TEXT.search(text or ''))


_SITE_DECL = [
    re.compile(r'(' + _TOOTH_PAT + r')\s+(?:implant\s+)?(?:site|space|ridge|gap|socket)\b', re.IGNORECASE),
    re.compile(r'(' + _TOOTH_PAT + r')\s+edentulous\b', re.IGNORECASE),
    re.compile(r'\b(?:edentulous|implant|missing|absent)\s+(?:(?:site|space|region|area|ridge|span|gap|socket)\s+)?'
               r'(?:(?:of|at|in)\s+)?(?:the\s+)?(' + _TOOTH_PAT + r')', re.IGNORECASE),
    re.compile(r'\b(?:site|space|socket|ridge|gap)\s+(?:of|at)\s+(?:the\s+)?(?:missing\s+|absent\s+)?('
               + _TOOTH_PAT + r')', re.IGNORECASE),
    re.compile(r'(' + _TOOTH_PAT + r')\s+(?:is|are)\s+(?:absent|missing)', re.IGNORECASE),
    # Lists: 'LR5 and LR6 implant planning sites', 'LR5 and LR6 are absent'
    re.compile(_TOOTH_LIST + r'\s+(?:implant\s+)?(?:planning\s+)?(?:sites?|spaces?|ridges?|gaps?|sockets?)\b',
               re.IGNORECASE),
    re.compile(_TOOTH_LIST + r'\s+(?:is|are)\s+(?:considered\s+|also\s+)?(?:absent|missing)', re.IGNORECASE),
]
_TOOTH_HEADING = re.compile(r'^\s*(?:the\s+)?' + _TOOTH_PAT + r'[^.\n]{0,25}?:', re.IGNORECASE)


def _site_teeth(line):
    out = {}
    for rx in _SITE_DECL:
        for m in rx.finditer(line or ''):
            for t in find_teeth(m.group(1)):
                out.setdefault(t.key(), t)
    return list(out.values())


def _site_blocks(text):
    """Paragraphs describing an implant site: from a line that declares a site
    to the next site declaration, a new tooth heading, or a blank line (a bare
    'LR5 site:' heading carries over a blank line)."""
    blocks, cur = [], None
    for line in (text or '').split('\n'):
        if not line.strip():
            if cur and len(cur['text'].strip()) > 40:
                blocks.append(cur)
                cur = None
            continue
        sites = _site_teeth(line)
        if sites:
            if cur:
                blocks.append(cur)
            cur = {'text': line, 'sites': sites}
        elif _TOOTH_HEADING.match(line):
            if cur:
                blocks.append(cur)
            cur = None
        elif cur:
            cur['text'] += '\n' + line
    if cur:
        blocks.append(cur)
    # Single-site report: every paragraph describes that site (reports split the
    # site into headed paragraphs — 'Adjacent teeth:', 'Comment:' — that never
    # repeat the site tooth), so the whole report is the site's block.
    keys = {s.key() for b in blocks for s in b['sites']}
    if len(keys) == 1:
        return [{'text': text, 'sites': blocks[0]['sites']}]
    return blocks


def _arch_x(t):
    return (t.pos - 0.5) * (-1 if t.side == 'right' else 1)


def _adjacent(a, b):
    return a.jaw == b.jaw and a.deciduous == b.deciduous and abs(_arch_x(a) - _arch_x(b)) == 1


_SURF_NOUN = (r'(?:aspect|surface|side|margin|lamina\s+dura|alveolar\s+(?:crest|bone)|crest|bone|'
              r'cortex|cortical\s+plate|PDL|periodontal\s+ligament|interdental\s+bone|septum|contact)')
# "distal to the LR6", "distal aspect of LR6"
_SURF_BEFORE = re.compile(r'\b(mesial|distal)(?:ly)?\s+(?:' + _SURF_NOUN + r'\s+)?(?:to|of|from)\s+(?:the\s+)?('
                          + _TOOTH_PAT + r')', re.IGNORECASE)
# "the LR6's distal aspect", "LR6 distal surface"
_SURF_AFTER = re.compile(r'(' + _TOOTH_PAT + r")(?:'s)?\s+(mesial|distal)\s+" + _SURF_NOUN, re.IGNORECASE)
# The sentence is about the neighbour tooth itself, or about a landmark whose
# position need not face the site.
_TOOTH_OWN = re.compile(r'\b(?:caries|carious|restor\w*|crown\w*|filling|amalgam|composite|root\s+canal|'
                        r'endodont\w*|root[- ]fill\w*|periapical|apical|apex|furcation)\b', re.IGNORECASE)
_LANDMARK = re.compile(r'\b(?:foramen|canal|loop|nerve|IDC|IAN|IDN)\b', re.IGNORECASE)


def check_site_facing(text):
    issues = []
    for blk in _site_blocks(text):
        sites = blk['sites']
        site_keys = {s.key() for s in sites}
        for sent in split_sentences(blk['text']):
            if _TOOTH_OWN.search(sent) or _LANDMARK.search(sent):
                continue
            teeth = find_teeth(sent)
            hits = [(m, m.group(1), m.start(2), m.group(2)) for m in _SURF_BEFORE.finditer(sent)]
            hits += [(m, m.group(2), m.start(1), m.group(1)) for m in _SURF_AFTER.finditer(sent)]
            for m, dir_word, tpos, ttext in hits:
                n = next((t for t in teeth if t.start == tpos), None)
                if n is None or n.key() in site_keys:
                    continue
                # Tooth already named earlier in the sentence: it is the subject.
                if any(t.key() == n.key() and t.start < m.start() for t in teeth):
                    continue
                adj = [s for s in sites if _adjacent(n, s)]
                dirs = {relation(n, s) for s in adj}
                if len(dirs) != 1:
                    continue
                facing = dirs.pop()
                if dir_word.lower() == facing:
                    continue
                span = m.group(0)
                site = ', '.join(s.label for s in adj)
                issues.append({
                    'class': 'direction', 'subtype': 'site_facing', 'sentence': sent, 'span': span,
                    'message': (f"Site direction check: '{span}' is in the description of the {site} "
                                f"site, but the {dir_word.lower()} surface of {n.label} faces away from "
                                f"that site — the surface facing it is the {facing} of {n.label}. "
                                f"Check which side of {n.label} the finding lies."),
                    'options': [_swap_dir_in_span(span, dir_word)],
                    'subject': site, 'target': n.label,
                })
    return issues


def _all_sites(text):
    out = {}
    for b in _site_blocks(text):
        for t in b['sites']:
            out.setdefault(t.key(), t)
    return list(out.values())


def _facing_hits(sent, sites):
    """(dir_word, tooth, facing_dir) for each 'surface of <neighbour>' phrase in a sentence,
    where the neighbour borders exactly one direction of the given sites."""
    keys = {s.key() for s in sites}
    teeth = find_teeth(sent)
    hits = [(m.group(1), m.start(2), m.group(0)) for m in _SURF_BEFORE.finditer(sent)]
    hits += [(m.group(2), m.start(1), m.group(0)) for m in _SURF_AFTER.finditer(sent)]
    out = []
    for dir_word, tpos, span in hits:
        n = next((t for t in teeth if t.start == tpos), None)
        if n is None or n.key() in keys:
            continue
        dirs = {relation(n, s) for s in sites if _adjacent(n, s)}
        if len(dirs) == 1:
            out.append((dir_word.lower(), n, dirs.pop(), span))
    return out


def restore_correct_facing(report, fill_ins, draft):
    """The model sometimes puts a mesial/distal chip on a neighbour surface the trainee
    already named correctly (the surface that faces the site). If one option restores the
    trainee's own facing-correct wording, apply it and drop the chip."""
    sites = _all_sites(draft)
    if not sites:
        return report, fill_ins
    keep = []
    for fi in fill_ins:
        ph = fi.get('placeholder') if isinstance(fi, dict) else None
        opts = fi.get('options') if isinstance(fi, dict) else None
        if not ph or not isinstance(opts, list) or len(opts) < 2 or ph not in report:
            keep.append(fi)
            continue
        i = report.index(ph)
        a = max(report.rfind('.', 0, i) + 1, report.rfind('\n', 0, i) + 1)
        e = report.find('.', i + len(ph))
        sent = report[a:(e if e >= 0 else len(report))]
        chosen = None
        for opt in opts:
            if not isinstance(opt, str):
                continue
            cand = sent.replace(ph, opt)
            for dir_word, n, facing, span in _facing_hits(cand, sites):
                # The trainee must have written this exact facing phrase (not just the
                # direction word somewhere near the tooth).
                if dir_word == facing and span.lower() in draft.lower() and ph not in draft:
                    chosen = opt
            if chosen:
                break
        if chosen:
            report = report.replace(ph, chosen, 1)
        else:
            keep.append(fi)
    return report, keep


# Healing state already written in the draft -> the matching option, applied, no chip.
_HEAL_STATES = [(re.compile(r'\bgraft', re.I), re.compile(r'\bgraft', re.I)),
                (re.compile(r'socket\s+outline', re.I), re.compile(r'(?<!no\s)(?<!without\s)residual\s+socket\s+outline|socket\s+outlines?\s+(?:is|are)\s+(?:visible|identified|seen)', re.I)),
                (re.compile(r'\bheal|infill', re.I), re.compile(r'\bheal(?:ed|ing)\b|bone\s+infill', re.I))]


def apply_stated_healing(report, fill_ins, draft):
    keep = []
    for fi in fill_ins:
        lab = ((fi.get('label') or '') + ' ' + (fi.get('placeholder') or '')) if isinstance(fi, dict) else ''
        opts = fi.get('options') if isinstance(fi, dict) else None
        if not re.search(r'heal', lab, re.I) or not isinstance(opts, list) or fi['placeholder'] not in report:
            keep.append(fi)
            continue
        said = [opt_rx for opt_rx, draft_rx in _HEAL_STATES if draft_rx.search(draft or '')]
        match = [o for o in opts if isinstance(o, str) and any(rx.search(o) for rx in said)]
        if len(said) == 1 and len(match) == 1:
            report = report.replace(fi['placeholder'], match[0], 1)
        else:
            keep.append(fi)
    return report, keep


def surface_silent_facing_fixes(report, corrections, draft):
    """A wrong (non-facing) surface in the draft that the model rewrote to the facing
    surface without saying so: add a visible correction so the trainee sees the change."""
    have = {(c.get('original') or '') for c in corrections if isinstance(c, dict)}
    for iss in check_site_facing(draft):
        span, fixed = iss['span'], (iss.get('options') or [''])[0]
        if span in report or span in have or not fixed:
            continue
        if re.search(re.escape(fixed), report, re.IGNORECASE) or \
                re.search(r'\b' + fixed.split()[0] + r'\b[^.\n]{0,30}' + re.escape(iss['target']), report, re.IGNORECASE):
            corrections.append({'original': span, 'suggested': fixed, 'type': 'sidedness',
                                'reason': 'Changed to the surface facing the site — confirm on the images.'})
    return corrections


# Labelled implant measurements. Priority order resolves overlaps
# ('vertical bone loss' is a defect, not a height).
_MEAS_LABELS = [
    ('defect', r'bone\s+(?:loss|resorption)|resorption|(?:periodontal|intra-?bony|infra-?bony|crestal|vertical)'
               r'\s+(?:bony\s+)?defect|attachment\s+loss|(?:below|from)\s+(?:the\s+)?CEJ'),
    ('foramen', r'mental\s+foramen'),
    ('cortical', r'cortical\s+(?:plate|bone|thickness|width)|cortex'),
    ('vertical', r'vertical(?:\s+(?:bone|height|dimension|available))+|bone\s+height|'
                 r'height\s+of\s+(?:the\s+)?(?:available\s+|residual\s+|alveolar\s+)?bone|'
                 r'(?:residual|available)\s+bone\s+height'),
    ('bl', r'bucco-?\s?(?:lingual|palatal)(?:ly)?|(?-i:\bB[LP]\b)|(?:ridge|crestal|alveolar)\s+width|'
           r'width\s+(?:at|of)\s+(?:the\s+)?(?:alveolar\s+)?(?:crest|ridge)'),
    ('md', r'mesio-?\s?distal(?:ly)?|(?-i:\bMD\b)|(?:edentulous|inter-?dental)\s+(?:space|span|gap)|'
           r'gap\s+(?:width|length)'),
]
_MEAS_RX = [(k, re.compile(r'\b(?:' + p + r')', re.IGNORECASE)) for k, p in _MEAS_LABELS]
_MEAS_RANGE = {
    'md': (4, 16, 'mesiodistal space'),
    'bl': (1.5, 16, 'buccolingual crest width'),
    'vertical': (2, 35, 'vertical bone height'),
    'cortical': (0.2, 5, 'cortical plate thickness'),
    'defect': (0, 12, 'bone loss depth'),
    'foramen': (0, 25, 'mental foramen distance'),
    'implant_d': (2.5, 7, 'implant diameter'),
    'implant_l': (4, 18, 'implant length'),
}
_MM_VAL = re.compile(r'(?<![\d.])(?<!\d,)(\d+(?:\.\d+)?)\s*mm\b')
# '... mm below the crest' is a LEVEL (where a value was taken), not a measurement.
_LEVEL_AFTER = re.compile(r'\s*(?:below|above|beneath|under|from|apical\s+to|coronal\s+to)\s+(?:the\s+)?'
                          r'(?:level\s+of\s+(?:the\s+)?)?(?:alveolar\s+)?(?:crest\w*|CEJ|cemento-?enamel|occlusal|margin)',
                          re.IGNORECASE)
# Decimal comma ('2,6 mm') or doubled point ('5..4 mm'): notation, never guess the digit.
_BAD_DECIMAL = re.compile(r'(?<![\d.,])(\d+)(,|\.\.)(\d+)\s*mm\b')
_IMPLANT_SENT = re.compile(r'\b(?:implant\w*|simulat\w*|fixture)\b', re.IGNORECASE)
_IMPLANT_DIM = re.compile(r'(?<![\d.])(\d+(?:\.\d+)?)\s*(?:mm\s*)?[x×]\s*(\d+(?:\.\d+)?)\s*mm\b')
_IMPLANT_D1 = re.compile(r'\bdiameter\s+(?:of\s+)?(?:approximately\s+)?(\d+(?:\.\d+)?)\s*mm\b|'
                         r'(?<![\d.])(\d+(?:\.\d+)?)\s*mm\s+(?:in\s+)?(?:diameter|wide)\b', re.IGNORECASE)
_IMPLANT_L1 = re.compile(r'\blength\s+(?:of\s+)?(?:approximately\s+)?(\d+(?:\.\d+)?)\s*mm\b|'
                         r'(?<![\d.])(\d+(?:\.\d+)?)\s*mm\s+(?:in\s+)?(?:length|long)\b', re.IGNORECASE)
_FOR_DIST = re.compile(
    r'(?<![\d.])(\d+(?:\.\d+)?)\s*mm\s+(?:(mesial|distal|anterior|posterior)(?:ly)?\s+)?(?:to|of|from)\s+'
    r'(?:the\s+)?(?:(?:mesial|distal)\s+)?(?:' + _SURF_NOUN + r'\s+)?(?:of\s+)?(?:the\s+)?(' + _TOOTH_PAT + r')',
    re.IGNORECASE)
_TO_CANAL = re.compile(r'\b(?:canal|foramen|IDC|IAN|IDN|nerve|loop)\b', re.IGNORECASE)


def _g(v):
    return '%g' % v


def _sentence_measures(sent):
    """(kind, value, span, offset) for each labelled mm value in one sentence,
    plus implant simulations (D, L, span, offset)."""
    meas, implants, used = [], [], []
    if _IMPLANT_SENT.search(sent):
        for m in _IMPLANT_DIM.finditer(sent):
            implants.append({'d': float(m.group(1)), 'l': float(m.group(2)),
                             'span': m.group(0), 'offset': m.start()})
            used.append((m.start(), m.end()))
        if not implants:
            d = _IMPLANT_D1.search(sent)
            ln = _IMPLANT_L1.search(sent)
            if d or ln:
                implants.append({'d': float(d.group(1) or d.group(2)) if d else None,
                                 'l': float(ln.group(1) or ln.group(2)) if ln else None,
                                 'span': None, 'offset': -1})
                for mm in (d, ln):
                    if mm:
                        meas.append(('implant_d' if mm is d else 'implant_l',
                                     float(mm.group(1) or mm.group(2)),
                                     _MM_VAL.search(mm.group(0)).group(0),
                                     mm.start() + _MM_VAL.search(mm.group(0)).start()))
                        used.append((mm.start(), mm.end()))
    labels = []
    for kind, rx in _MEAS_RX:
        for m in rx.finditer(sent):
            if any(not (m.end() <= a or m.start() >= b) for _, a, b in labels):
                continue
            labels.append((kind, m.start(), m.end()))
    labels.sort(key=lambda x: x[1])
    for v in _MM_VAL.finditer(sent):
        if any(a <= v.start() < b for a, b in used) or not _outside_brackets(sent, v.start()):
            continue
        if _LEVEL_AFTER.match(sent, v.end()):
            meas.append((None, float(v.group(1)), v.group(0), v.start()))
            continue
        before = [lab for lab in labels if lab[2] <= v.start() and v.start() - lab[2] <= 200]
        if before:
            kind = before[-1][0]
        else:
            after = [lab for lab in labels if lab[1] >= v.end() and lab[1] - v.end() <= 30]
            if not after:
                meas.append((None, float(v.group(1)), v.group(0), v.start()))
                continue
            kind = after[0][0]
        meas.append((kind, float(v.group(1)), v.group(0), v.start()))
    return meas, implants


def _plaus_issue(sent, kind, value, span, offset, n_sites=1, implant_span=None):
    if kind is None:
        if value < 100:
            return None
        lo, hi, name = 0, 99, 'measurement'
    else:
        lo, hi, name = _MEAS_RANGE[kind]
        if kind == 'md':
            hi *= max(1, n_sites)
    if lo <= value <= hi:
        return None
    slip = value >= 100 or (value > hi and lo <= value / 10 <= hi)
    why = (' This looks like a decimal point slip.' if slip else '')
    shown = implant_span or span
    msg = (f"Measurement plausibility: '{shown}' as a {name} is outside the usual range "
           f"({_g(lo)}-{_g(hi)} mm).{why} Re-measure on the images; keep the value only if it is right.")
    return {'class': 'consistency', 'chip': 'measure', 'kind': kind or 'value', 'name': name,
            'sentence': sent, 'span': shown, 'offset': offset, 'message': msg,
            'options': [shown, '__ x __ mm' if implant_span else '__ mm']}


# A lesion's own dimensions ('9.8 mm mesiodistal x 9.1 mm buccolingual') are not
# implant-site measurements and must not be range-checked as such.
_LESION_SENT = re.compile(r'\b(?:lesion|mass|masses|radiolucen\w*|radiopa\w*|cyst\w*|tumou?r|'
                          r'odontome?|calcif\w*|opacit\w*|lucenc\w*)\b', re.IGNORECASE)


def check_decimal_notation(text):
    issues = []
    for sent in split_sentences(text):
        for m in _BAD_DECIMAL.finditer(sent):
            fixed = m.group(1) + '.' + m.group(3) + ' mm'
            issues.append({'class': 'consistency', 'chip': 'measure', 'kind': 'notation',
                           'name': 'decimal notation', 'sentence': sent, 'span': m.group(0),
                           'offset': m.start(),
                           'message': (f"Number notation: '{m.group(0)}' uses a decimal comma or a "
                                       f"doubled point. Choose the intended value or re-type it."),
                           'options': [fixed, '__ mm']})
    return issues


def check_implant_plausibility(text):
    issues = []
    blocks = _site_blocks(text)
    # A span of contiguous sites ('LR5 and LR6') can be several teeth wide: scale the
    # MD limit by every site named anywhere in the report, not only in this paragraph.
    all_sites = max(len({s.key() for b in blocks for s in b['sites']}), 1)
    for sent in split_sentences(text):
        n_sites = max([len(b['sites']) for b in blocks if sent in b['text']] + [all_sites])
        lesion = bool(_LESION_SENT.search(sent))
        meas, implants = _sentence_measures(sent)
        for kind, value, span, off in meas:
            if lesion and kind not in ('implant_d', 'implant_l', None):
                continue
            iss = _plaus_issue(sent, kind, value, span, off, n_sites)
            if iss:
                issues.append(iss)
        for imp in implants:
            if imp['span'] is None:
                continue  # single diameter/length values were checked above
            for kind, value in (('implant_d', imp['d']), ('implant_l', imp['l'])):
                iss = _plaus_issue(sent, kind, value, imp['span'], imp['offset'], implant_span=imp['span'])
                if iss:
                    issues.append(iss)
                    break
    return issues


def _block_facts(text):
    md, bl, vert, foramen, implants = [], [], [], [], []
    for sent in split_sentences(text):
        meas, imps = _sentence_measures(sent)
        implants += imps
        for kind, value, _span, _off in meas:
            if kind == 'md':
                md.append(value)
            elif kind == 'bl':
                bl.append(value)
            elif kind == 'vertical' and _TO_CANAL.search(sent):
                vert.append(value)
        if re.search(r'\bmental\s+foramen\b', sent, re.IGNORECASE):
            for m in _FOR_DIST.finditer(sent):
                t = find_teeth(m.group(3))[0]
                d = (m.group(2) or '').lower()
                foramen.append((float(m.group(1)), _CANON.get(d), t))
    return {'md': md, 'bl': bl, 'vert': vert, 'foramen': foramen, 'implants': implants}


def check_implant_arithmetic(text):
    issues = []
    blocks = _site_blocks(text) or [{'text': text or '', 'sites': []}]
    all_imps = _block_facts(text)['implants']
    seen = set()

    def add(iss):
        if iss['message'] not in seen:
            seen.add(iss['message'])
            issues.append(iss)

    for blk in blocks:
        f = _block_facts(blk['text'])
        sites = blk['sites']
        site = ('the ' + ', '.join(s.label for s in sites) + ' site') if sites else 'the site'
        imps = f['implants'] or (all_imps if len(all_imps) == 1 else [])
        d_vals = [i['d'] for i in imps if i.get('d')]
        l_vals = [i['l'] for i in imps if i.get('l')]
        md = f['md'][0] if f['md'] else None
        # (a)/(d) mental foramen distances to two different teeth vs MD space
        by_tooth = {}
        for val, d, t in f['foramen']:
            by_tooth.setdefault(t.key(), (val, d, t))
        if md is not None and len(by_tooth) >= 2:
            (v1, d1, t1), (v2, d2, t2) = list(by_tooth.values())[:2]
            total = v1 + v2
            if total > md + 0.05:
                add({'class': 'consistency', 'span': '', 'sentence': '', 'options': [],
                     'message': (f"Arithmetic check ({site}): the mental foramen is {_g(v1)} mm from "
                                 f"{t1.label} and {_g(v2)} mm from {t2.label} (total {_g(total)} mm), "
                                 f"more than the stated mesiodistal space of {_g(md)} mm — the foramen "
                                 f"(about 2-4 mm wide) lies between these points. One measurement is "
                                 f"likely wrong: re-measure.")})
            elif v1 < md and v2 < md:
                facing_ok = True
                for val, d, t in ((v1, d1, t1), (v2, d2, t2)):
                    adj = [s for s in sites if _adjacent(t, s)]
                    want = {relation(t, s) for s in adj}
                    if d and len(want) == 1 and d not in want:
                        facing_ok = False
                if facing_ok:
                    add({'class': 'implant_advisory', 'advisory': True, 'span': '', 'sentence': '',
                         'options': [],
                         'message': (f"The mental foramen lies within {site}'s mesiodistal span "
                                     f"({_g(v1)} mm from {t1.label}, {_g(v2)} mm from {t2.label}; space "
                                     f"{_g(md)} mm). Say so in the Comment — it limits implant position "
                                     f"and depth here.")})
        # (b) narrowest crest width vs simulated diameter + 1.5 mm each side
        if f['bl'] and d_vals:
            w, dmax = min(f['bl']), max(d_vals)
            if w < dmax + 3:
                add({'class': 'implant_advisory', 'advisory': True, 'span': '', 'sentence': '',
                     'options': [],
                     'message': (f"Ridge width ({site}): the narrowest stated crest width ({_g(w)} mm) is "
                                 f"less than the simulated implant diameter ({_g(dmax)} mm) + 3 mm "
                                 f"(1.5 mm of bone each side). The ridge may be narrow for this diameter "
                                 f"at that point — state it in the Comment or review the simulation.")})
        # (c) implant length vs vertical height to the canal/foramen, 2 mm margin
        if f['vert'] and l_vals:
            h, lmax = min(f['vert']), max(l_vals)
            if lmax > h - 2:
                add({'class': 'implant_advisory', 'advisory': True, 'span': '', 'sentence': '',
                     'options': [],
                     'message': (f"Safety margin ({site}): the simulated implant length ({_g(lmax)} mm) "
                                 f"leaves less than the 2 mm safety margin above the canal/foramen "
                                 f"(vertical bone {_g(h)} mm). State the margin in the Comment or review "
                                 f"the simulation.")})
    return issues


def check_implant(text, clinical_question='', implant=None):
    """All implant-planning checks; [] unless this is an implant case.
    implant=True/False is the trainee's checked answer; None = read the text."""
    if implant is False or (implant is None and not is_implant_context(text, clinical_question)):
        return []
    return check_site_facing(text) + check_implant_plausibility(text) + check_implant_arithmetic(text)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

# Sentences addressed to the reviewer/trainee rather than the referrer. In the
# report body they look like findings and get copied to PACS unnoticed, so any
# such sentence outside a placeholder becomes a chip that must be resolved.
_VERIFY_VERB = r"(?:confirmed|clarified|verified|checked|determined|assessed|established|excluded)"
_TO_REFERRER = r"(?!\s+(?:clinically|by\s+(?:the\s+)?(?:referring|treating|operating)\b))"
_REVIEWER_LANG = re.compile(
    r"\b(?:requires?|needs?|warrants?)\s+(?:further\s+)?(?:clarification|confirmation|checking|verification)\b"
    + _TO_REFERRER +
    r"|\b(?:should|must|needs?\s+to|has\s+to|is\s+to|are\s+to|to|yet\s+to)\s+be\s+" + _VERIFY_VERB + r"\b"
    + _TO_REFERRER +
    r"|\bif\s+(?:this\s+is\s+|it\s+is\s+|these\s+are\s+)?confirmed\b"
    r"|\bTBC\b"
    r"|\bplease\s+(?:confirm|check|verify|clarify|review|select)\b"
    r"|\btrainee\b"
    r"|\b(?:the\s+)?(?:operating\s+|referring\s+|treating\s+)?(?:surgeon|clinician|referrer|dentist|practitioner)\s+(?:should|must|may\s+wish\s+to|is\s+advised\s+to)\b"
    r"|\b(?:in|from|per)\s+the\s+draft\b"
    r"|\b(?:check|verify|confirm)\s+(?:on\s+)?the\s+images\b"
    r"|\bunclear\s+from\s+the\s+(?:draft|description|report)\b",
    re.IGNORECASE)


def _outside_brackets(text, pos):
    return text.count('[', 0, pos) <= text.count(']', 0, pos)


def check_reviewer_language(text):
    """Report-body sentences that speak to the reviewer, not the referrer."""
    issues = []
    for m in _REVIEWER_LANG.finditer(text or ''):
        if not _outside_brackets(text, m.start()):
            continue
        starts = [text.rfind('. ', 0, m.start()) + 2, text.rfind('\n', 0, m.start()) + 1]
        c = text.rfind('Comment: ', 0, m.start())
        if c >= 0:
            starts.append(c + len('Comment: '))
        start = max(starts)
        lab = re.match(r'(?:UR|UL|LR|LL)\S{0,3}:\s*', text[start:m.start()])
        if lab:
            start += lab.end()
        end = text.find('.', m.end())
        nl = text.find('\n', m.end())
        end = len(text) if end < 0 else end + 1
        if 0 <= nl < end:
            end = nl
        span = text[start:end].strip()
        if not span or '[' in span or ']' in span:
            continue
        if any(i['span'] == span for i in issues):
            continue
        issues.append({
            'class': 'reviewer_language', 'span': span,
            'message': ('Report text addressed to the reviewer, not the referrer ("' + m.group(0)
                        + '"). Check the images, then rewrite it as a finding or remove it.'),
        })
    return issues


_LABEL_DASH = re.compile(
    r'(^|\n|:\s|\.\s)((?:UR|UL|LR|LL)(?:\s?[1-8]|[A-E])\b'
    r'(?:\s*(?:,|and|to|-)\s*(?:UR|UL|LR|LL)(?:\s?[1-8]|[A-E])\b)*)\s*[\u2014\u2013]\s*(?=[A-Z])')


def normalise_label_dashes(text):
    """'LL8 — The LL8 is...' -> 'LL8: The LL8 is...'. Bracketed spans (chips)
    are left untouched so placeholders still match their fill-ins."""
    parts = re.split(r'(\[[^\[\]\n]*\])', text or '')
    for i in range(0, len(parts), 2):
        parts[i] = _LABEL_DASH.sub(lambda m: m.group(1) + m.group(2) + ': ', parts[i])
    return ''.join(parts)


_NEG_RE = re.compile(r"\b(?:no|without)\s+(?:definite|distinct|clear|obvious|convincing|evidence\s+of|"
                     r"radiographic\s+evidence\s+of)?\s*([^.;\n]{3,120})", re.IGNORECASE)
_GENERIC = set("""identified evidence definite distinct further finding findings significant demonstrated
noted visible seen appears appear there which although though should within region clear obvious
convincing radiographic imaging images image present abnormality abnormal change changes feature
features other elsewhere about approximately associated""".split())


def _key_words(fragment):
    return [w for w in re.findall(r'[a-z]{5,}', fragment.lower()) if w not in _GENERIC]


def check_invented_negatives(report, draft):
    """Negative statements in the AI report about something the draft never
    mentions (e.g. 'no fracture line is identified' when the draft is silent on
    fractures). An invented negative is an invented finding."""
    issues = []
    if not report or not draft:
        return issues
    draft_l = draft.lower()
    # 'rest normal' shorthand licenses expanded normal/negative statements.
    if re.search(r'\b(?:rest|remainder|otherwise|remaining\s+\w+)\b[^.\n]{0,25}\b(?:normal|unremarkable|nad)\b',
                 draft_l):
        return issues
    for m in _NEG_RE.finditer(report):
        line = report[report.rfind('\n', 0, m.start()) + 1:]
        if re.match(r'\s*no\s+(?:confirmed\s+)?caries\s+or\s+apical\s+pathology\s+elsewhere', line,
                    re.IGNORECASE):
            continue  # house closing line
        if not _outside_brackets(report, m.start()):
            continue
        keys = _key_words(m.group(1))
        if not keys or any(k in draft_l or k[:-1] in draft_l for k in keys):
            continue
        start = max(report.rfind('. ', 0, m.start()) + 2, report.rfind('\n', 0, m.start()) + 1)
        c = report.rfind('Comment: ', 0, m.start())
        if c >= 0 and c + 9 > start:
            start = c + 9
        end = report.find('.', m.end())
        end = len(report) if end < 0 else end + 1
        span = report[start:end].strip()
        if not span or '[' in span or ']' in span or any(i['span'] == span for i in issues):
            continue
        issues.append({
            'class': 'invented_negative', 'span': span,
            'message': ('The report states a negative finding your draft does not contain ("'
                        + span[:80] + '"). Check the images: keep it only if you assessed this.'),
        })
    return issues


def validate_text(text, clinical_question='', is_output=False, implant=None):
    issues = []
    issues += check_directions(text)
    issues += check_structure_jaw(text)
    issues += check_absent_then_described(text)
    issues += check_vertucci(text)
    issues += check_measurements(text, is_output=is_output)
    if clinical_question:
        issues += check_question_laterality(clinical_question, text)
    dir_spans = {i['span'] for i in issues if i['class'] == 'direction'}
    issues += [i for i in check_implant(text, clinical_question, implant)
               if not (i['class'] == 'direction' and i['span'] in dir_spans)]
    issues += check_decimal_notation(text)   # every CBCT report, not only implant cases
    return issues


_ACCEPT_REJECT_HINT = 'Insert to include, or Remove to omit.'


def dedupe_fill_ins(parsed):
    """Two chips with the same placeholder text are one choice: the page
    replaces every copy of a placeholder at once, so the second chip only
    duplicates the first (and its hint, e.g. 'must match the body', is moot)."""
    seen, out = {}, []
    for fi in parsed.get('fill_ins') or []:
        ph = fi.get('placeholder')
        if ph and ph in seen:
            first = seen[ph]
            opts = list(first.get('options') or [])
            for o in fi.get('options') or []:
                if o not in opts:
                    opts.append(o)
            if opts:
                first['options'] = opts
                first['type'] = 'options'
            continue
        if ph:
            seen[ph] = fi
        out.append(fi)
    if 'fill_ins' in parsed:
        parsed['fill_ins'] = out


def _ensure_orphan_fill_ins(parsed):
    """Every [bracketed placeholder] in report_text must have a fill-in chip."""
    report = parsed.get('report_text') or ''
    have = {fi.get('placeholder') for fi in parsed.get('fill_ins', [])}
    for m in re.finditer(r'\[[^\[\]\n]{2,300}\]', report):
        ph = m.group(0)
        if ph in have or any(ph in h for h in have if h):
            continue
        inner = ph[1:-1].strip()
        if re.fullmatch(r'[_\s.x×mm]*', inner) or '__' in inner:
            parsed.setdefault('fill_ins', []).append({
                'placeholder': ph, 'label': 'Missing value', 'type': 'free_text',
                'hint': 'Measure on the images and enter, or remove.'})
        else:
            parsed.setdefault('fill_ins', []).append({
                'placeholder': ph, 'label': 'Optional line', 'type': 'options',
                'options': [inner], 'hint': _ACCEPT_REJECT_HINT})
        have.add(ph)


def _chip(report, fill_ins, iss):
    """Turn a surviving impossible phrase into an options fill-in (never guesses)."""
    span = iss['span']
    if not iss.get('options') or span not in report or ('[' + span + ']') in report:
        return report
    ph = '[' + span + ']'
    fill_ins.append({
        'placeholder': ph, 'label': 'Check direction' if iss['class'] == 'direction' else 'Check',
        'type': 'options', 'options': iss['options'] + [span],
        'hint': iss['message'] + ' Choose the wording that matches the images '
                '(the last option keeps your original).',
    })
    # Every copy (e.g. findings AND Comment) shares one chip: the frontend
    # replaces all occurrences of a placeholder, so one choice fixes both.
    return report.replace(span, ph)


_COURTESY_RE = re.compile(r'\[Thank you for referring[^\]\n]*\]\s*\n?', re.IGNORECASE)


def _letter_suffix(n):
    """Digit-free unique suffix: 1 -> 'b', 25 -> 'z', 26 -> 'ba', ... (unbounded)."""
    out = ''
    while n:
        n, r = divmod(n, 26)
        out = 'abcdefghijklmnopqrstuvwxyz'[r] + out
    return out


def _chip_measure(report, fill_ins, iss):
    """Plausibility chip for one implausible value: the value (in its own
    sentence) becomes a digit-free placeholder; options keep the trainee's
    value or give a blank to re-measure. The number is never edited."""
    sent, span = iss.get('sentence') or '', iss['span']
    i = report.find(sent) if sent else -1
    while i >= 0 and not _outside_brackets(report, i):
        i = report.find(sent, i + 1)
    if i < 0:
        return report
    pos = i + iss['offset']
    if report[pos:pos + len(span)] != span:
        return report
    base = '[check ' + iss['name'] + ' __ mm'
    taken = set(fi.get('placeholder') for fi in fill_ins if isinstance(fi, dict))
    ph, n = base + ']', 0
    while ph in taken or ph in report:
        n += 1
        if n > 200:                      # pathological input: leave the report unchanged
            return report
        ph = base + ' (' + _letter_suffix(n) + ')]'
    fill_ins.append({
        'placeholder': ph, 'label': 'Check measurement', 'type': 'options',
        'options': list(iss['options']),
        'hint': iss['message'] + ' The first option keeps your value; the second leaves a blank '
                'to fill after re-measuring.',
    })
    return report[:pos] + ph + report[pos + len(span):]


def _courtesy_below_referral(head, rest):
    """The courtesy line belongs directly below the referral section, never above it."""
    m = _COURTESY_RE.search(head)
    if not m:
        return head, rest
    line = m.group(0).strip()
    head = (head[:m.start()] + head[m.end():]).lstrip('\n')
    if not head.endswith('\n'):
        head += '\n'
    return head, '\n' + line + '\n\n' + rest.lstrip('\n')


# ---------------------------------------------------------------------------
# Artefact chip: offered (never asserted) when the draft reports a finding at a
# high-density object, where beam hardening can mimic or mask it.
# ---------------------------------------------------------------------------

ARTEFACT_LINE = ("Beam hardening and streak artefacts associated with the dental restorations "
                 "partially obscure the crowns of the present dentition and may mask/mimic dental "
                 "caries.")
_DENSE_OBJECT = re.compile(
    r'\b(restor\w*|filling|amalgam|composite|crowned|(?:metal|porcelain|pfm|full|ceramic)[- ]crown|'
    r'post(?![-\w])|obturat\w*|gutta|root[- ]?fill\w*|implant\w*|metal\w*)\b', re.IGNORECASE)
_NEAR_FINDING = re.compile(
    r'\b(radiolucen\w*|lucen\w*|caries|carious|defect|gap|void|resorption|widen\w*|'
    r'fracture\w*|crack\w*|lesion|rarefaction)\b', re.IGNORECASE)
_ARTEFACT_WORD = re.compile(r'\barte?[fi]act\w*|beam[- ]hardening|streak', re.IGNORECASE)
_ARTEFACT_HINT = ("A finding lies next to a restoration or other dense object; beam hardening can "
                  "mimic or hide it. Insert only if artefact limited your assessment, otherwise Remove.")


def needs_artefact_chip(draft):
    """True if one draft sentence names a dense object AND a finding, and the draft
    itself never mentions artefact (then the trainee's own wording is used)."""
    if not draft or _ARTEFACT_WORD.search(draft):
        return False
    return any(_DENSE_OBJECT.search(s) and _NEAR_FINDING.search(s)
               for s in split_sentences(draft))


def _apply_artefact_chip(report, fill_ins, draft):
    """Guarantee the artefact line is a chip, never asserted prose (unless the
    trainee raised artefact themselves)."""
    if _ARTEFACT_WORD.search(draft or ''):
        return report
    ph = '[' + ARTEFACT_LINE + ']'
    # AI-written artefact prose the draft never mentioned -> replace with the chip.
    for sent in split_sentences(report):
        if _ARTEFACT_WORD.search(sent) and sent in report and not _inside_brackets(report, sent):
            report = report.replace(sent, ph if ph not in report else '', 1)
    if needs_artefact_chip(draft) and ph not in report:
        m = re.search(r'^[^\n]*no further finding[^\n]*$', report, re.IGNORECASE | re.MULTILINE) \
            or re.search(r'^\s*comment\s*:', report, re.IGNORECASE | re.MULTILINE) \
            or re.search(r'^\[please note', report, re.IGNORECASE | re.MULTILINE)
        if m:
            report = report[:m.start()] + ph + '\n\n' + report[m.start():]
        else:
            report = report.rstrip() + '\n\n' + ph
    if ph in report and not any(fi.get('placeholder') == ph for fi in fill_ins):
        fill_ins.append({'placeholder': ph, 'label': 'Artefact line', 'type': 'options',
                         'options': [ARTEFACT_LINE], 'hint': _ARTEFACT_HINT})
    return re.sub(r'\n{3,}', '\n\n', report)


def _inside_brackets(text, fragment):
    i = text.find(fragment)
    return i >= 0 and text.rfind('[', 0, i) > text.rfind(']', 0, i)


_DRAFT_NUM = re.compile(r'(?<![\d.,])(\d+(?:(?:\.\.|\.|,)\d+)?)(?=\s*(?:mm\b|[xX×]\s*\d))')
_OUT_NUM = re.compile(r'(?<![\d.])(\d+(?:\.\d+)?)(?![\d])')


def _num(v):
    try:
        return round(float(v.replace('..', '.').replace(',', '.')), 3)
    except ValueError:
        return None


def restore_values_into_chips(report, fill_ins, corrections):
    """When a correction replaced the trainee's number(s) with blank(s), offer each number
    back as the FIRST option of its blank (decimal comma / doubled point normalised), so one
    click keeps it. Numbers and blanks are paired in order."""
    by_ph = {fi.get('placeholder'): fi for fi in fill_ins if isinstance(fi, dict)}
    for c in corrections or []:
        if not isinstance(c, dict):
            continue
        orig, sug = c.get('original') or '', c.get('suggested') or ''
        vals = [m.group(1) for m in _DRAFT_NUM.finditer(orig)]
        phs = [p for p in _PLACEHOLDER_RE.findall(sug) if p in by_ph and p in report]
        if not vals or len(vals) != len(phs):
            continue
        for v, ph in zip(vals, phs):
            fi = by_ph[ph]
            norm = '%g mm' % _num(v)
            opts = [o for o in (fi.get('options') or []) if o != norm]
            fi['options'] = [norm] + opts
            if fi.get('type') != 'options':
                fi['type'] = 'options'
    return fill_ins


def dropped_measurements(draft, report, fill_ins):
    """Measurements the trainee wrote that appear nowhere in the output — neither in the
    report text nor as a fill-in option. The AI must never lose a trainee's number (it
    tends to when the sentence around it is garbled), so each one is surfaced."""
    seen_out = {_num(m.group(1)) for m in _OUT_NUM.finditer(report or '')}
    for fi in fill_ins or []:
        if isinstance(fi, dict):
            for o in fi.get('options') or []:
                if isinstance(o, str):
                    seen_out |= {_num(m.group(1)) for m in _OUT_NUM.finditer(o.replace(',', '.'))}
    out, done = [], set()
    for m in _DRAFT_NUM.finditer(draft or ''):
        if not _outside_brackets(draft, m.start()):
            continue
        v = _num(m.group(1))
        if v is None or v in seen_out or v in done:
            continue
        done.add(v)
        a = max(0, m.start() - 35)
        ctx = re.sub(r'\s+', ' ', draft[a:m.end() + 25]).strip()
        out.append((m.group(1), ('\u2026' if a else '') + ctx + '\u2026'))
    return out


# A sentence that only announces that a framework / case type does NOT apply
# ("This is not implant planning, so the implant framework is not applicable").
# The frameworks are applied silently; this is noise for the trainee.
_META_NOT_APPLICABLE = re.compile(
    r"\b(?:framework|checklist|completion mode)\b[^.\n]{0,80}\b(?:not applicable|does not apply|"
    r"doesn't apply|not apply|not relevant|not required|n/a)\b|"
    r"\b(?:not applicable|does not apply|not relevant)\b[^.\n]{0,60}\bframework\b|"
    r"\bnot\s+(?:an?\s+)?(?:implant|surgical|endodontic|third[- ]molar|orthognathic)"
    r"(?:[- ]planning)?\s+(?:case|scan|referral|request|study)\b|"
    r"\bnot\s+(?:an?\s+)?implant[- ]planning\s+(?:case|scan|referral|request|study)\b"
    r"[^.\n]{0,80}\b(?:not applicable|does not apply|not apply|not relevant|not used|not needed)\b",
    re.IGNORECASE)
_SENTENCE_SPLIT = re.compile(r'(?<=[.!?])\s+')


_EXPLICIT_META = re.compile(r'\b(?:framework|checklist|completion mode)\b', re.IGNORECASE)


def _norm_ws(t):
    return ' '.join((t or '').lower().split())


def _drop_meta_sentences(text, explicit_only=False, draft=''):
    """Remove sentences that only announce a framework / case type does not
    apply. Returns (new_text, removed_sentences). With explicit_only (used for
    report_text) a sentence must name a framework/checklist/mode, and a
    sentence that appears in the trainee's draft is never removed."""
    if not text or not _META_NOT_APPLICABLE.search(text):
        return text, []
    dn = _norm_ws(draft)
    removed, out_lines = [], []
    for line in text.split('\n'):
        if not _META_NOT_APPLICABLE.search(line):
            out_lines.append(line)
            continue
        kept = []
        for sent in _SENTENCE_SPLIT.split(line):
            drop = bool(_META_NOT_APPLICABLE.search(sent))
            if drop and explicit_only and (not _EXPLICIT_META.search(sent)
                                           or (dn and _norm_ws(sent) in dn)):
                drop = False
            (removed if drop else kept).append(sent)
        if kept:
            out_lines.append(' '.join(kept))
    if not removed:
        return text, []
    return '\n'.join(out_lines).strip(), removed


def strip_framework_meta(parsed, draft=''):
    """Remove sentences that announce a framework or case type does not apply,
    from the answer, report_text and must_check. Frameworks apply silently.
    In report_text only explicit framework wording is removed, never a sentence
    from the trainee's draft, and every removal is shown as a soft warning.
    Records how many fields were changed in parsed['meta_stripped'] (live tests
    use it to check the prompt itself no longer produces this text)."""
    changed = 0
    if parsed.get('answer'):
        new, rem = _drop_meta_sentences(parsed['answer'])
        if rem:
            parsed['answer'] = new
            changed += 1
    if parsed.get('report_text'):
        # Only the findings body: the kept referral section is the referrer's
        # own words and is never altered.
        head, body = split_referral(parsed['report_text'])
        new_body, rem = _drop_meta_sentences(body, explicit_only=True, draft=draft)
        if rem:
            parsed['report_text'] = (head.rstrip('\n') + '\n\n' + new_body) if head.strip() else new_body
            changed += 1
            warns = parsed.setdefault('soft_warnings', [])
            for r in rem:
                warns.append('Removed from the report (not a finding): "' + r.strip()[:160] + '"')
    ins = parsed.get('insights')
    if isinstance(ins, dict) and isinstance(ins.get('must_check'), list):
        kept = [m for m in ins['must_check']
                if not (isinstance(m, str) and _META_NOT_APPLICABLE.search(m))]
        if len(kept) != len(ins['must_check']):
            ins['must_check'] = kept
            changed += 1
    parsed['meta_stripped'] = changed


_IMPLANT_DISCLAIMER_RES = [
    re.compile(r'\[?Some estimated? bone measurements[^\]\n]*?angulations? of interest\.?\]?', re.IGNORECASE),
    re.compile(r'\[?It is suggested that the surgeon planning implant placement[^\]\n]*?'
               r'appropriate software\.?(?:\s*The measurements given[^\]\n]*?illustrative purposes\.?)?\]?',
               re.IGNORECASE),
]


_IMPLANT_TEETH_HEADING = re.compile(r'(^[ \t]*)(?:Neighbouring|Neighboring|Adjacent)\s+teeth\s*:', re.IGNORECASE | re.MULTILINE)
_IMPLANT_ANATOMY_HEADING = re.compile(
    r'(^[ \t]*)(?:(?:Relevant|Adjacent|Local|Regional)\s+)?(?:Anatomy|Anatomical\s+structures)\s*:',
    re.IGNORECASE | re.MULTILINE)


def enforce_implant_disclaimers(parsed, clinical_question='', draft='', implant=None):
    """The two implant-planning disclaimers belong ONLY to implant planning
    (or a ridge / graft referral), and there as accept/remove placeholders.
    Elsewhere they are removed (with their chips); in an implant case a plain
    (already accepted) disclaimer is turned into a placeholder with its chip."""
    report = parsed.get('report_text') or ''
    if not report:
        return
    try:
        from cbct_frameworks import implant_framework_applies
        applies = implant_framework_applies(clinical_question, draft, implant)
    except Exception:  # pure-module fallback: never block the report
        return
    fill_ins = list(parsed.get('fill_ins') or [])
    head, body = split_referral(report)
    if applies:
        # House headings for the implant block (user decision, Dec 2026).
        body = _IMPLANT_TEETH_HEADING.sub(r'\1Adjacent teeth:', body)
        body = _IMPLANT_ANATOMY_HEADING.sub(r'\1Adjacent anatomical structures:', body)
    for rx in _IMPLANT_DISCLAIMER_RES:
        for m in list(rx.finditer(body)):
            span = m.group(0)
            if not applies:
                body = body.replace(span, '')
                fill_ins = [f for f in fill_ins
                            if not (isinstance(f, dict) and f.get('placeholder') == span)]
                continue
            if span.startswith('[') and span.endswith(']'):
                continue
            text = span.strip('[]').strip()
            ph = '[' + text + ']'
            body = body.replace(span, ph, 1)
            fill_ins.append({'placeholder': ph, 'label': 'Implant disclaimer', 'type': 'options',
                             'options': [text], 'hint': 'Insert to include, or Remove to omit.'})
    if body == split_referral(report)[1]:
        return
    if not applies:
        body = re.sub(r'\n{3,}', '\n\n', re.sub(r'[ \t]+\n', '\n', body)).strip('\n')
    parsed['report_text'] = (head.rstrip('\n') + '\n\n' + body) if head.strip() else body
    parsed['fill_ins'] = fill_ins


def apply_validation(parsed, draft='', clinical_question='', implant=None):
    """Run the deterministic net over the draft and the AI output; mutate parsed.

    Adds visible soft warnings, turns surviving impossible phrases into options
    fill-ins, auto-corrects closed-table classification errors in report_text,
    and guarantees every placeholder has a chip. Implant advisories (issues
    with 'advisory': True — no chip, nothing in report_text) are appended to
    parsed['insights']['must_check'] and listed in parsed['validator_advisories'].
    Returns the list of issues.
    """
    dedupe_fill_ins(parsed)
    strip_framework_meta(parsed, draft=draft)
    enforce_implant_disclaimers(parsed, clinical_question, draft, implant)
    full_report = parsed.get('report_text') or ''
    report_head, report = split_referral(full_report)
    report_head, report = _courtesy_below_referral(report_head, report)
    _draft_head, draft = split_referral(draft)
    warnings = list(parsed.get('soft_warnings') or [])
    fill_ins = list(parsed.get('fill_ins') or [])
    corrections = list(parsed.get('corrections') or [])
    seen_msgs = set()
    all_issues = []

    def warn(msg):
        if msg not in seen_msgs:
            seen_msgs.add(msg)
            warnings.append(msg)

    advisories = []

    def advise(msg):
        if msg not in advisories:
            advisories.append(msg)

    report = blank_placeholder_numbers(report, fill_ins)
    clean_option_blanks(fill_ins)
    out_issues = validate_text(report, clinical_question, is_output=True, implant=implant) if report else []
    draft_issues = validate_text(draft, clinical_question, implant=implant) if draft else []
    out_spans = {(i['class'], i['span']) for i in out_issues}

    for iss in out_issues:
        all_issues.append(iss)
        if iss.get('advisory'):
            advise(iss['message'])
            continue
        if iss.get('chip') == 'measure':
            report = _chip_measure(report, fill_ins, iss)
            warn(iss['message'])
            continue
        if iss['class'] == 'classification' and iss.get('fixed_sentence') and iss['span'] in report:
            report = report.replace(iss['span'], iss['fixed_sentence'], 1)
            corrections.append({'original': iss['span'], 'suggested': iss['fixed_sentence'],
                                'reason': iss['message'][:120], 'type': 'terminology'})
            warn(iss['message'] + ' Corrected in the report — please confirm.')
            continue
        report = _chip(report, fill_ins, iss)
        warn(iss['message'])

    for iss in draft_issues:
        if (iss['class'], iss['span']) in out_spans:
            continue
        all_issues.append(iss)
        if iss.get('advisory'):
            advise(iss['message'])
            continue
        if iss.get('chip') == 'measure':
            before = report
            report = _chip_measure(report, fill_ins, iss)
            warn(iss['message'] if report != before else
                 iss['message'] + ' (This was in your draft — confirm the value in the final report.)')
            continue
        # The AI may split the sentence so the output alone no longer shows the
        # error (e.g. tooth in the previous sentence) — if the draft's wrong
        # phrase survives verbatim, still give it a chip.
        if iss.get('options') and iss['span'] in report:
            report = _chip(report, fill_ins, iss)
            warn(iss['message'])
            continue
        if report and iss['class'] in ('direction', 'anatomy', 'classification', 'identity'):
            warn(iss['message'] + ' (This was in your draft — confirm the final report states '
                 'what you actually saw.)')
        else:
            warn(iss['message'])

    # Reviewer-directed sentences in the body become a chip the trainee must
    # rewrite or remove, so they cannot be copied to PACS by accident.
    if report:
        for iss in check_reviewer_language(report):
            all_issues.append(iss)
            ph = '[' + iss['span'] + ']'
            if iss['span'] in report and ph not in report:
                report = report.replace(iss['span'], ph)
                fill_ins.append({
                    'placeholder': ph, 'label': 'Rewrite or remove', 'type': 'free_text',
                    'options': [],
                    'hint': ('This sentence speaks to the reviewer, not the referrer. Check the '
                             'images, then type the finding as it should read, or remove it.'),
                })
            warn(iss['message'])
        for iss in check_invented_negatives(report, draft):
            all_issues.append(iss)
            ph = '[' + iss['span'] + ']'
            if iss['span'] in report and ph not in report:
                report = report.replace(iss['span'], ph)
                fill_ins.append({
                    'placeholder': ph, 'label': 'Not in your draft', 'type': 'options',
                    'options': [iss['span']],
                    'hint': ('Your draft does not mention this. Keep it only if you checked it on '
                             'the images; otherwise remove it or type what you saw.'),
                })
            warn(iss['message'])
        report = _apply_artefact_chip(report, fill_ins, draft)
        report = normalise_label_dashes(report)

    if full_report and draft:
        report, fill_ins = restore_correct_facing(report, fill_ins, draft)
        report, fill_ins = apply_stated_healing(report, fill_ins, draft)
        fill_ins = restore_values_into_chips(report, fill_ins, corrections)
        corrections = surface_silent_facing_fixes(report, list(corrections or []), draft)
        # A direction/anatomy correction whose original wording stands in the final report
        # was not applied (e.g. its chip was undone above): don't show it.
        corrections = [c for c in corrections if not (
            isinstance(c, dict) and c.get('type') in ('sidedness', 'anatomy_check')
            and c.get('original') and c['original'] in report)]
        for val, ctx in dropped_measurements(draft, report, fill_ins):
            msg = (f"Your measurement {val} mm (\u2018{ctx}\u2019) is no longer in the report — "
                   f"re-enter it in the matching box or the report text before signing.")
            if msg not in advisories:
                advisories.append(msg)
            warn(msg)
    parsed['report_text'] = report_head + report if full_report else full_report
    parsed['fill_ins'] = fill_ins
    parsed['corrections'] = corrections
    parsed['soft_warnings'] = warnings
    # Implant advisories (no chip) join the "check before signing" list.
    if advisories:
        ins = parsed.get('insights')
        if not isinstance(ins, dict):
            ins = parsed['insights'] = {}
        mc = ins.get('must_check')
        mc = list(mc) if isinstance(mc, list) else []
        mc += [a for a in advisories if a not in mc]
        ins['must_check'] = mc
        parsed['validator_advisories'] = advisories
    dedupe_fill_ins(parsed)
    _ensure_orphan_fill_ins(parsed)
    parsed['validator_issues'] = [{'class': i['class'], 'message': i['message']} for i in all_issues]
    return all_issues


# ---------------------------------------------------------------------------
# Clinical question found inside a pasted draft
# ---------------------------------------------------------------------------

_CQ_HEADINGS = re.compile(
    r'^\s*(questions?\s+for\s+the\s+radiologist|clinical\s+indications?|clinical\s+details|'
    r'clinical\s+(?:history|information|question)|reason\s+for\s+(?:referral|scan)|'
    r'referral\s+(?:reason|details|question))\s*:?\s*(.*)$', re.IGNORECASE)
_SECTION_END = re.compile(
    r'^\s*(findings|report|radiology\s+report|impression|comment|conclusion)\b\s*:?', re.IGNORECASE)


def split_referral(text):
    """Split text into (referral_section, rest).

    The referral section ('Questions for the Radiologist' etc.) is the
    referrer's words, kept unchanged at the top of the report. It must not be
    validated as findings (its tooth would always 'match' the question) and
    must never be turned into chips.
    """
    lines = (text or '').split('\n')
    for i, line in enumerate(lines):
        if not _CQ_HEADINGS.match(line):
            continue
        j = i + 1
        inline = bool(_CQ_HEADINGS.match(line).group(2).strip())
        seen_content = inline
        # "Heading: question text" on one line — the section is that line only;
        # otherwise the findings that follow would be swallowed into it.
        while not inline and j < len(lines):
            nxt = lines[j]
            if _SECTION_END.match(nxt) or _CQ_HEADINGS.match(nxt):
                break
            if not nxt.strip():
                if seen_content:
                    break
            else:
                seen_content = True
            j += 1
        head = '\n'.join(lines[:j])
        rest = '\n'.join(lines[j:])
        return head + ('\n' if rest else ''), rest
    return '', text or ''


def extract_clinical_question(draft):
    """Return the referral question text found under a recognised heading, or ''."""
    lines = (draft or '').splitlines()
    for i, line in enumerate(lines):
        m = _CQ_HEADINGS.match(line)
        if not m:
            continue
        collected = [m.group(2).strip()] if m.group(2).strip() else []
        for nxt in ([] if collected else lines[i + 1:]):
            if _SECTION_END.match(nxt) or _CQ_HEADINGS.match(nxt):
                break
            if not nxt.strip():
                if collected:
                    break
                continue
            collected.append(nxt.strip())
        text = ' '.join(collected).strip()
        if text:
            return text[:1000]
    return ''
