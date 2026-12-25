"""Deterministic density / signal / echogenicity POLARITY check.

Catches a descriptor whose polarity cannot fit the interpretation it is given
in the same sentence, e.g. "hyperdense areas suggestive of gliosis" (gliosis
is hypodense on CT), "radiopaque cyst", "restricted diffusion with high ADC".
The model cannot see the images, so it never chooses: an ERROR-tier match in
the output becomes a one-click options chip on the descriptor (expected word
first, the trainee's word last), and the hint says the interpretation may be
the wrong word instead. QUESTION-tier matches (entities with real exceptions)
only add a soft warning. Pure module: no Flask, no network.

Precision over recall: a false chip on a correct report is worse than a miss.
A descriptor is linked to an entity only when it directly modifies it (at most
two words between, none a preposition), when a link phrase joins them
("... in keeping with / suggestive of ..."), or when the entity is the subject
("the cyst appears radiopaque"). Negated descriptors, mixed-density sentences
and per-row rescue words (recognised exceptions) never fire.
"""
import re

# ---------------------------------------------------------------- vocabulary
_HYPERDENSE = r'(?:hyperdens\w*|hyper-?attenuat\w*|high[- ]attenuation|high[- ]density)'
_HYPODENSE = r'(?:hypodens\w*|hypo-?attenuat\w*|low[- ]attenuation|low[- ]density)'
_OPAQUE = r'(?:radio-?pa(?:que|city|cities)|radiodense|sclerotic|sclerosis)'
_LUCENT = r'(?:radio-?lucen(?:t|cy|cies)|lucen(?:t|cy|cies)|rarefied)'
_T2_LOW = (r'(?:(?:T2|STIR)(?:[- ]weighted)?[- ]?(?:hypointens\w*|low[- ]signal|dark)|'
           r'(?:hypointens\w*|low[- ]signal|dark) on (?:T2|STIR)\w*)')
_T1_LOW = (r'(?:T1(?:[- ]weighted)?[- ]?(?:hypointens\w*|low[- ]signal|dark)|'
           r'(?:hypointens\w*|low[- ]signal|dark) on T1\w*)')
_T1_HIGH = (r'(?:T1(?:[- ]weighted)?[- ]?(?:hyperintens\w*|high[- ]signal|bright)|'
            r'(?:hyperintens\w*|high[- ]signal|bright) on T1\w*)')
_ECHOGENIC = r'(?:hyperechoi?c\w*|echogenic\w*)'
_ANECHOIC = r'(?:anechoic)'
_HYPOECHOIC = r'(?:hypoechoi?c\w*)'
_LYTIC = r'(?:lytic|osteolytic)'

_NEGATION = re.compile(r'\b(?:no|not|without|absence of|absent|non|nor|never|negative for)\b[\w\s,-]{0,25}$',
                       re.IGNORECASE)
_MIXED = re.compile(r'\b(?:mixed|respectively|heterogeneous\w*|variable|partly|partially|part[- ]solid|'
                    r'combination|alternating|ground[- ]glass)\b', re.IGNORECASE)
_LINK = (r'(?:in keeping with|consistent with|suggestive of|suggesting|compatible with|representing|'
         r'likely to represent|likely|typical of|characteristic of|due to|in favour of|favouring|'
         r'represents?|indicating|indicative of|which is|probably|presumed|thought to be|'
         r'(?:most )?likely represents?)')
# Words that may sit between a descriptor and the noun it modifies ("hyperdense
# area of gliosis" is caught by the link-phrase form, not this one).
_FILLER_BLOCK = re.compile(r'^(?:in|within|of|with|and|or|around|adjacent|to|at|along|near|containing|'
                           r'but|from|surrounding|between|beneath|below|above|over|than|versus|vs|'
                           r'relative|compared|on|by|into|across|abutting|next|after|before|plus)$',
                           re.IGNORECASE)
_SENT_SPLIT = re.compile(r'(?<=[.;!?])\s+|\n+')


def _rx(s):
    return re.compile(s, re.IGNORECASE)


# Each row: descriptor regex (p), entity regex (i), expected word, rescue regex
# (any match in the sentence suppresses the row), tier, and the hint fact.
ROWS = [
    # ---------------- CT attenuation ----------------
    dict(id='ct_hyper_lowent', p=_HYPERDENSE,
         i=r'(?:gliosis|gliotic|encephalomalaci\w*|(?:old|chronic|established|remote) (?:\w+ )?infarct\w*|'
           r'CSF|cerebrospinal fluid|(?:simple|arachnoid) cysts?|lipomas?|macroscopic fat|fat|fatty|'
           r'pneumoperitoneum|pneumatosis|emphysema\w*|gas|air)',
         exp='hypodense', rescue=r'calcif|h(?:a)?emorrh|blood|bleed|contrast|thromb|protein|'
                                  r'\bSAH\b|h(?:a)?ematom|bosniak|mineral|iodin|clot|metal|clip|coil|'
                                  r'h(?:a)?emosiderin|dense\s+media|enhanc',
         tier='error', fact="{ent} is low attenuation (hypodense) on CT"),
    dict(id='ct_hypo_highent', p=_HYPODENSE,
         i=r'(?:calcifi\w*|calculus|calculi|(?:renal|ureteric|vesical|bladder|urinary) stones?|'
           r'bone islands?|enostos\w*|metallic|surgical clips?)',
         exp='hyperdense', rescue=r'gallstone|cholelith|cholesterol|\brim\b|\bwall\b|filling defect|'
                                  r'thromb|surround|adjacent|around|halo|non-?calcified|uncalcified|'
                                  r'peri\w*|oedema|edema|fat',
         tier='error', fact="{ent} is high attenuation (hyperdense) on CT"),
    dict(id='ct_hypo_acute_blood', p=_HYPODENSE,
         i=r'(?:acute (?:\w+ )?(?:h(?:a)?emorrh\w*|h(?:a)?ematoma|subdural|extradural|epidural|bleed|blood)|'
           r'acute (?:SDH|EDH|SAH|ICH))',
         exp='hyperdense', rescue=r'acute[- ]on[- ]chronic|hyperacute|an(?:a)?emi|swirl|coagulopath|'
                                  r'anticoag|chronic|old',
         tier='question',
         fact="Acute blood is usually hyperdense on CT. Check the density, or state why it is low "
              "(hyperacute, anaemia, coagulopathy)."),
    dict(id='ct_hyper_fluid', p=_HYPERDENSE,
         i=r'(?:(?:pleural |pericardial )?effusions?|ascites|free fluid)',
         exp='', rescue=r'h(?:a)?em|blood|contrast|protein|empy|pus|complex|biconvex|crescent|dural',
         tier='question',
         fact="Hyperdense fluid suggests blood (or contrast, pus). Is this haemothorax, "
              "haemoperitoneum or a haemorrhagic collection?"),
    # ---------------- MRI signal ----------------
    dict(id='mr_t2low_fluid', p=_T2_LOW,
         i=r'(?:simple (?:\w+ )?cysts?|CSF|cerebrospinal fluid|(?:vasogenic |cytotoxic )?o?edema|'
           r'hydronephrosis|simple fluid|free fluid|effusion)',
         exp='T2 hyperintense', rescue=r'h(?:a)?emorrh|protein|debris|blood|flow|calcif|h(?:a)?emosiderin|'
                                       r'mucin|gas|air|susceptib|fibro|methaemo|methemo',
         tier='error', fact="{ent} is T2 hyperintense (bright) on MRI"),
    dict(id='mr_t1low_fat', p=_T1_LOW,
         i=r'(?:lipomas?|macroscopic fat|fat[- ]containing|fatty (?:lesion|marrow|tissue)|fat)',
         exp='T1 hyperintense', rescue=r'fat[- ]?(?:sat\w*|suppress\w*)|\bSTIR\b|\bFS\b|dixon|water|'
                                       r'opposed|out[- ]of[- ]phase|loss of',
         tier='error', fact="{ent} is T1 hyperintense (bright) on MRI without fat suppression"),
    dict(id='mr_t1high_simplecyst', p=_T1_HIGH,
         i=r'(?:simple (?:\w+ )?cysts?)',
         exp='', rescue=r'protein|h(?:a)?emorrh|blood|fat[- ]?(?:sat|suppress)',
         tier='question',
         fact="A simple cyst is T1 dark. T1 bright suggests a proteinaceous or haemorrhagic cyst: "
              "which is it?"),
    # ---------------- Ultrasound ----------------
    dict(id='us_echo_simplecyst', p=_ECHOGENIC,
         i=r'(?:simple (?:\w+ )?cysts?|simple fluid|hydronephrosis)',
         exp='anechoic', rescue=r'debris|\bwall\b|septa|\brim\b|h(?:a)?emorrh|internal|complex|sludge|'
                                r'calcif|fat|posterior|enhancement',
         tier='error', fact="{ent} is anechoic on ultrasound"),
    dict(id='us_anechoic_stone', p=_ANECHOIC,
         i=r'(?:calculus|calculi|gallstones?|(?:renal |ureteric |bladder )?stones?|calcifi\w*)',
         exp='echogenic', rescue=r'surround|around|adjacent|\brim\b|bile|fluid|lumen|containing|within',
         tier='error', fact="{ent} is echogenic, usually with acoustic shadowing, on ultrasound"),
    dict(id='us_hypo_steatosis', p=_HYPOECHOIC,
         i=r'(?:steatosis|fatty (?:liver|infiltration|change)|hepatic fat\w*)',
         exp='hyperechoic', rescue=r'sparing|focal|spared',
         tier='error', fact="Hepatic steatosis makes the liver hyperechoic (bright) on ultrasound"),
    # ---------------- Radiograph / bone ----------------
    dict(id='xr_lucent_opaqueent', p=_LUCENT,
         i=r'(?:sclerotic metastas\w*|osteoblastic \w*|bone islands?|enostos\w*|consolidation|'
           r'pleural effusions?|effusions?|collapse)',
         exp='opacity', rescue=r'mixed|cavit|air bronchogram|gas|pneumatocele|around|surround|'
                               r'halo|\brim\b|margin|lucent line|air',
         tier='error', fact="{ent} is radiopaque (dense), not lucent"),
    dict(id='xr_opaque_lucentent', p=_OPAQUE + r'|(?:opacit(?:y|ies))',
         i=r'(?:(?:osteo)?lytic (?:metastas\w*|lesions?)|pneumothora\w*|emphysema\w*|bullae?|bullous)',
         exp='lucency', rescue=r'mixed|margin|\brim\b|border|halo|surround|around|adjacent|'
                               r'collapse|consolidat|effusion|drain|chest tube',
         tier='error', fact="{ent} is lucent, not dense"),
]

# Dentoalveolar CBCT: closed lists of entities whose density is fixed.
# Mixed entities (cemento-osseous dysplasia, fibrous dysplasia, ossifying
# fibroma, odontome, cementoblastoma, CEOT/AOT, osteomyelitis, MRONJ,
# malignancy) are deliberately absent.
_DENT_LUCENT_ENT = (r'(?:cysts?|keratocysts?|OKC|granulomas?|(?:periapical |apical )?abscess\w*|'
                    r'rarefying osteitis|ameloblastomas?|caries|carious (?:lesion|cavity)|'
                    r'(?:external |internal )?(?:root )?resorption|follic\w*|PDL widening)')
_DENT_OPAQUE_ENT = (r'(?:enostos\w*|(?:idiopathic )?osteosclerosis|(?:dense )?bony islands?|'
                    r'bone islands?|condensing osteitis|sclerosing osteitis|exostos\w*|tor(?:us|i)|'
                    r'osteomas?|sialoliths?|root fillings?|root-fillings?|gutta[- ]percha|'
                    r'hypercementosis)')
_DENT_RESCUE = (r'\brim\b|halo|margin|border|periphery|capsule|beneath|around|surround\w*|within|'
                r'\bvoid|mixed|restoration|crown|filling material|calcif\w* (?:within|in)|'
                r'internal (?:septa|calcif)|odontom|cemento|fibro|osteomyel|mronj|'
                r'sequestr|tooth|teeth|crown|enamel')
CBCT_ROWS = [
    dict(id='dent_opaque_lucentent', p=_OPAQUE + r'|' + _HYPERDENSE, i=_DENT_LUCENT_ENT,
         exp='radiolucent', rescue=_DENT_RESCUE, tier='error',
         fact="{ent} is radiolucent on CBCT"),
    dict(id='dent_lucent_opaqueent', p=_LUCENT + r'|' + _HYPODENSE, i=_DENT_OPAQUE_ENT,
         exp='radiopaque', rescue=_DENT_RESCUE, tier='error',
         fact="{ent} is radiopaque on CBCT"),
]

# Special sentence-level contradictions (no entity table).
_RESTRICTED = re.compile(r'\b(?:restrict\w* (?:diffusion|on DWI)|diffusion restrict\w*|'
                         r'restricts? diffusion)\b', re.IGNORECASE)
_HIGH_ADC = re.compile(r'\b(?:(?:high|raised|increased|elevated|bright)\s+ADC|ADC\s+(?:values?\s+)?'
                       r'(?:is\s+|are\s+)?(?:high|raised|increased|elevated|hyperintens\w*|bright)|'
                       r'hyperintens\w*\s+on\s+(?:the\s+)?ADC)\b', re.IGNORECASE)
_T2_SHINE = re.compile(r'shine|facilitat|T2 effect|respectively', re.IGNORECASE)


# ---------------------------------------------------------------- matching
def _outside_brackets(text, pos):
    return text.rfind('[', 0, pos) <= text.rfind(']', 0, pos)


def _negated(sentence, start):
    return bool(_NEGATION.search(sentence[max(0, start - 40):start]))


def _entity_label(m_text):
    t = m_text.strip()
    return t[:1].upper() + t[1:] if t else t


def _match_row(row, sentence):
    """Yield (descriptor_match, entity_text) for each linkage of row in sentence."""
    p_rx = _rx(r'\b(?:' + row['p'] + r')')
    i_rx = _rx(r'\b(?:' + row['i'] + r')\b')
    for pm in p_rx.finditer(sentence):
        if _negated(sentence, pm.start()):
            continue
        after = sentence[pm.end():]
        # (1) direct modification: descriptor + up to two non-preposition words + entity
        m = re.match(r'\s+((?:[\w-]+\s+){0,2}?)(' + row['i'] + r')\b', after, re.IGNORECASE)
        if m and not any(_FILLER_BLOCK.match(w) for w in m.group(1).split()):
            yield pm, m.group(2)
            continue
        # (2) descriptor ... link phrase ... entity (no full stop between; short window)
        m = re.match(r'[^.;]{0,60}?\b' + _LINK + r'\s+(?:an?\s+|the\s+)?((?:[\w-]+\s+){0,3}?)('
                     + row['i'] + r')\b', after, re.IGNORECASE)
        if m and not any(_FILLER_BLOCK.match(w) for w in m.group(1).split()):
            yield pm, m.group(2)
            continue
    # (3) entity is the subject: "the cyst appears radiopaque"
    for im in i_rx.finditer(sentence):
        m = re.match(r'\s+(?:\w+\s+){0,1}?(?:is|are|appears?|is seen as|seen as|which is|demonstrates?|'
                     r'shows?|measures? [\w. ]{0,12}? and is)\s+(?:(?:mildly|markedly|slightly|'
                     r'predominantly|uniformly|homogeneously|densely|diffusely|well[- ]defined|'
                     r'well[- ]corticated|corticated|rounded|ovoid|and)\s+){0,3}(' + row['p'] + r')\b',
                     sentence[im.end():], re.IGNORECASE)
        if m:
            start = im.end() + m.start(1)
            if _negated(sentence, start):
                continue
            pm = re.compile(re.escape(m.group(1))).search(sentence, start)
            if pm:
                yield pm, im.group(0)


def find_issues(text, is_cbct=False):
    """Return polarity issues in text (outside brackets). Each issue:
    {row, tier, word, expected, entity, sentence, offset, message}."""
    issues = []
    if not text:
        return issues
    rows = CBCT_ROWS if is_cbct else ROWS
    pos = 0
    for sentence in _SENT_SPLIT.split(text):
        if not sentence.strip():
            continue
        s_start = text.find(sentence, pos)
        pos = s_start + len(sentence) if s_start >= 0 else pos
        if _MIXED.search(sentence):
            continue
        for row in rows:
            if row['rescue'] and re.search(row['rescue'], sentence, re.IGNORECASE):
                continue
            for pm, ent in _match_row(row, sentence):
                if s_start < 0 or not _outside_brackets(text, s_start + pm.start()):
                    continue
                fact = row['fact'].format(ent=_entity_label(ent))
                word = pm.group(0)
                issues.append(dict(
                    row=row['id'], tier=row['tier'], word=word, expected=row['exp'],
                    entity=ent, sentence=sentence, offset=s_start + pm.start(),
                    message=(fact + (f": '{word}' does not fit. Choose what the images show; if "
                                     f"'{word}' is right, the interpretation needs revising."
                                     if row['tier'] == 'error' else ''))))
                break  # one linkage per row per sentence
        if not is_cbct and _RESTRICTED.search(sentence) and _HIGH_ADC.search(sentence) \
                and not _T2_SHINE.search(sentence):
            m = _HIGH_ADC.search(sentence)
            if s_start >= 0 and _outside_brackets(text, s_start + m.start()):
                issues.append(dict(
                    row='mr_restricted_high_adc', tier='question', word=m.group(0), expected='',
                    entity='restricted diffusion', sentence=sentence, offset=s_start + m.start(),
                    message="Restricted diffusion means DWI bright with LOW ADC. High ADC with DWI "
                            "bright is T2 shine-through: which is it?"))
    # One issue per descriptor position; at most 3 (precision over volume).
    seen, out = set(), []
    for iss in issues:
        if iss['offset'] in seen:
            continue
        seen.add(iss['offset'])
        out.append(iss)
    return out[:3]


def _unique_placeholder(base, report, fill_ins):
    taken = {fi.get('placeholder') for fi in fill_ins if isinstance(fi, dict)}
    ph, n = '[' + base + ']', 0
    letters = 'bcdefghijklmnopqrstuvwxyz'
    while ph in taken or ph in report:
        if n >= len(letters):
            return None
        ph = '[' + base + ' (' + letters[n] + ')]'
        n += 1
    return ph


def apply_polarity(parsed, draft='', is_cbct=False, body_start=0):
    """Mutate parsed: chip each ERROR-tier issue in report_text (from body_start,
    so a kept referral section is never touched), add one soft warning per
    QUESTION-tier issue, and warn when the draft had an error that the output
    changed without a chip. Returns the issues found in the output."""
    report = parsed.get('report_text') or ''
    fill_ins = list(parsed.get('fill_ins') or [])
    warnings = list(parsed.get('soft_warnings') or [])

    def warn(msg):
        if msg not in warnings:
            warnings.append(msg)

    head, body = report[:body_start], report[body_start:]
    out_issues = find_issues(body, is_cbct=is_cbct)
    # Replace right-to-left so earlier offsets stay valid.
    for iss in sorted(out_issues, key=lambda x: -x['offset']):
        if iss['tier'] != 'error' or not iss['expected']:
            warn('Density/signal check: ' + iss['message'])
            continue
        word, start = iss['word'], iss['offset']
        if body[start:start + len(word)] != word:
            continue
        expected = iss['expected']
        if word[:1].isupper():
            expected = expected[:1].upper() + expected[1:]
        ph = _unique_placeholder(expected.lower() + '/' + word.lower(), report, fill_ins)
        if not ph:
            continue
        fill_ins.append({
            'placeholder': ph, 'label': 'Check density/signal', 'type': 'options',
            'options': [expected, word],
            'hint': iss['message'][:240],
        })
        body = body[:start] + ph + body[start + len(word):]
        warn("Density/signal check: '" + word + "' does not fit '" + iss['entity']
             + "'. Choose the word that matches the images.")

    # Draft had an error-tier mismatch that the output dropped without a chip:
    # the AI changed the trainee's descriptor (or interpretation) silently.
    out_rows = {i['row'] for i in out_issues}
    offered = ' '.join(' '.join(str(o) for o in (f.get('options') or []))
                       for f in fill_ins if isinstance(f, dict)).lower()
    for d in find_issues(draft or '', is_cbct=is_cbct):
        if d['tier'] != 'error' or d['row'] in out_rows or d['word'].lower() in offered:
            continue
        warn("Density/signal check: your draft said '" + d['word'] + "' with '" + d['entity']
             + "'. The finalised text changed this; confirm it matches the images.")

    parsed['report_text'] = head + body
    parsed['fill_ins'] = fill_ins
    parsed['soft_warnings'] = warnings
    return out_issues


_POLARITY_WORD = re.compile(
    r'\b(?:hyper|hypo|iso)(?:dens\w*|-?attenuat\w*|intens\w*|echoi?c\w*)|\banechoic\b|\bechogenic\b|'
    r'\bradio-?(?:lucen\w*|pa(?:que|city))\b|\blucen\w*|\bsclerotic\b', re.IGNORECASE)


def demote_polarity_corrections(parsed):
    """When a density/signal chip is in the report, a correction that differs
    from its original ONLY by a polarity word AND whose suggested text carries
    that chip's placeholder duplicates the chip (typed 'consistency' it raised a
    red contradiction overlay over the same point). Retype only that correction
    'terminology': the unfilled chip stays the copy gate. A direct word-to-word
    polarity flip (no chip placeholder in 'suggested') keeps its type and its
    hard blocker."""
    report = parsed.get('report_text') or ''
    chips = [f for f in parsed.get('fill_ins') or []
             if isinstance(f, dict) and f.get('type') == 'options'
             and (f.get('placeholder') or '') in report and f.get('placeholder')
             and len([o for o in (f.get('options') or []) if _POLARITY_WORD.search(str(o))]) >= 2]
    if not chips:
        return

    def rest(t):  # the text with every polarity word, slash and bracket removed
        return _POLARITY_WORD.sub(' ', re.sub(r'[\[\]/]', ' ', t)).lower().split()

    for c in parsed.get('corrections') or []:
        if not isinstance(c, dict) or c.get('type') == 'terminology':
            continue
        o, g = (c.get('original') or ''), (c.get('suggested') or '')
        words = {m.group(0).lower() for m in _POLARITY_WORD.finditer(o)}
        if not words or rest(o) != rest(g):
            continue
        for f in chips:
            opts = {str(x).lower() for x in f.get('options') or []}
            if f['placeholder'] in g and words & opts:
                c['type'] = 'terminology'
                break
