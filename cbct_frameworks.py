"""
Case-type frameworks for the CBCT reporting prompt — injected per case.

Only the frameworks relevant to THIS referral are sent with the request
(selected from the clinical question + draft). This keeps the system
prompt static and shorter, and stops the model from pattern-matching an
unrelated case type's content into the report.

Each framework lists what a consultant-grade report on that case type
must address, as GENERAL descriptors — no worked clinical examples, so
nothing case-specific can be copied into an unrelated report.

Sources: Patel & Harvey, Guidelines for reporting on CBCT scans (IEJ);
EADMFR/SEDENTEXCT; AAOMR implant imaging position paper; Winter, Pell &
Gregory and Ericson & Kurol classifications; settled oral-radiology
textbook knowledge (White & Pharoah). See docs plan for the full list.
"""
import re

# ---------------------------------------------------------------------------
# Framework texts
# ---------------------------------------------------------------------------

SURGICAL = (
    "SURGEON'S CHECKLIST — the referral concerns removal, extraction, exposure or surgery of a "
    "tooth, root, supernumerary or lesion. Read the draft as the OPERATING SURGEON planning that "
    "procedure and fill review.surgeon_checklist. For each item relevant to THIS case: status "
    "'stated' (the trainee's finding in a few words) or 'not stated' (note = a short question to "
    "the trainee). Not-stated items are QUESTIONS ONLY — never add them to report_text and never "
    "as placeholders, unless the item is needed to answer the referral question itself. Items "
    "(use those relevant; max 10, most decision-relevant first): position — angulation and depth / "
    "bone coverage; root number, form, divergence or fusion; root curvature or dilaceration — its "
    "level (cervical/middle/apical third) and DIRECTION relative to the path of removal (there is no "
    "validated angle threshold — never state one); bulbous or hypercementosed apex; ankylosis signs "
    "(PDL space / lamina dura); associated follicle, cyst or periapical lesion; dense bone at or "
    "around the roots and whether it is separate from or fused to the root (fusion suggests "
    "cementoblastoma; cemento-osseous dysplasia carries infection and healing risk after "
    "extraction); buccal and lingual/palatal cortical plate thickness or perforation (thin or absent "
    "lingual plate -> lingual nerve risk); adjacent tooth — resorption, distal cervical caries, "
    "contact, bone loss; ID canal — position relative to the roots, contact, cortical interruption, "
    "narrowing, deflection, darkening of the root; mental foramen / anterior loop; maxilla — antral "
    "floor relationship and intervening bone (oroantral communication risk), tuberosity bone, nasal "
    "floor, nasopalatine canal."
)

THIRD_MOLAR = (
    "THIRD MOLAR: angulation (Winter) and depth / ramus relationship (Pell & Gregory — use the "
    "reference table, and only if the trainee stated the features); crown and root form; "
    "relationship of each root to the ID canal — buccal, lingual, inferior or between the roots; "
    "contact without intervening bone; canal cortex intact or interrupted; canal narrowing or "
    "deflection; darkening of the root where crossed. CBCT does not show the nerve itself — describe "
    "the canal. Lingual cortical plate over the roots; second molar — distal cervical caries, "
    "resorption, bone loss; pericoronal space and any cystic change. Upper third molars: antral "
    "floor relationship and intervening bone, tuberosity."
)

CANINE = (
    "ECTOPIC / UNERUPTED CANINE: for each canine — position in three planes (buccal / mid-alveolar / "
    "palatal; mesio-distal relative to the adjacent incisor and premolar roots; vertical level of "
    "the cusp relative to the bony crest and adjacent roots); long-axis angulation; contact with each "
    "adjacent root and, for each contact, presence and grade of root resorption (Ericson & Kurol — "
    "use the reference table; describe location along the root); follicle width and any cystic "
    "change; ankylosis signs; root form and apex relationship to the nasal floor / antrum; retained "
    "deciduous canine and its root status. Describe — the choice between exposure and alignment, "
    "removal or monitoring belongs to the orthodontist/surgeon."
)

SUPERNUMERARY = (
    "SUPERNUMERARY / ODONTOME: number; morphology (conical, tuberculate, supplemental, odontome — "
    "use the definitions in the glossary); orientation (normal, inverted, horizontal); position — "
    "buccal or palatal, vertical level, relation to the midline; relationship to the nasopalatine "
    "canal, nasal floor and adjacent permanent roots (contact, displacement, resorption, fusion); "
    "effect on eruption of the permanent dentition; depth from the buccal and palatal cortices "
    "(surgical access); follicle / cystic change; ankylosis signs. Size only if the trainee "
    "measured it."
)

ENDODONTIC = (
    "ENDODONTIC (Patel & Harvey report content): for each tooth in question — coronal status "
    "(restoration, access cavity; CBCT is not a primary caries test — state the artefact limitation "
    "only if the trainee flagged it); root number, curvature and canal configuration (Vertucci — "
    "reference table only); root filling — apical extent, density/voids, unfilled canals, posts, "
    "separated instruments, perforation or near-perforation; root resorption — internal vs external "
    "(cervical / inflammatory / replacement) and its location; root fracture signs (fracture line, "
    "isolated narrow or 'J-shaped' periradicular bone loss) — CBCT sensitivity for fracture is "
    "limited, especially near root fillings; periapical status — PDL space, lamina dura, and any "
    "lesion described by site, size, margins and effect on adjacent structures; relationship to "
    "the antral floor (mucosal thickening adjacent to an apex), ID canal and mental foramen. Express "
    "diagnostic confidence ('typical of' vs 'may represent A or B') and order differentials by "
    "likelihood."
)

LESION = (
    "JAW LESION (Patel & Harvey descriptors): site (periapical, pericoronal, inter-radicular, "
    "non-dental bone) and relationship to tooth roots; size in three labelled axes if measured; "
    "shape; margins (well/ill-defined, corticated, sclerotic, punched-out, moth-eaten); internal "
    "structure (radiolucent, radiopaque, mixed, ground-glass, septa, calcification); effects on "
    "surroundings — expansion, cortical thinning/perforation, displacement vs resorption of teeth, "
    "displacement or erosion of the ID canal / antral floor. Then a radiological impression with "
    "explicit confidence and differentials ordered by likelihood. Ask whether previous imaging "
    "exists for comparison. A monitoring interval only if the trainee proposes one or it is settled "
    "guidance — never invent one. Aggressive features (ill-defined destructive margins, cortical "
    "breach, spiking resorption, widened PDL of adjacent teeth) -> the Comment states urgent "
    "specialist referral / biopsy is advised."
)

SINUS = (
    "MAXILLARY SINUS / OROANTRAL: antral floor integrity; relationship of each relevant root to the "
    "floor and the intervening bone; mucosal thickening described as an imaging observation (never "
    "'sinusitis'), its location and whether it is adjacent to a tooth with apical disease (possible "
    "odontogenic source); dome-shaped soft tissue (retention cyst) described, not over-called; "
    "septa; ostium/drainage only if within the field of view; any defect or communication with the "
    "oral cavity described by site and size if measured. CBCT shows anatomy, not infection."
)

IMPLANT = (
    "IMPLANT PLANNING (UK house style) — the REQUIRED per-site structure. Write one block per "
    "planned site (a short site heading if several), in this order. Each item the trainee stated "
    "is reported as stated; each item they did NOT state is a labelled blank (see the head of "
    "this block).\n"
    "  1. HEALING: bone infill, residual socket outline, retained root / residual odontogenic "
    "disease, graft or augmentation material.\n"
    "  2. MESIODISTAL (MD) SPACE between the neighbouring teeth at THREE levels: alveolar crest, "
    "mid-root and the subocclusal / cervical level, lamina dura to lamina dura (or root surface to "
    "root surface), on the axial or panoramic-curve reconstruction parallel to the occlusal "
    "plane; plus whether the neighbouring roots converge or tip into the site.\n"
    "  3. BUCCOLINGUAL (BL) RIDGE WIDTH on the cross-sectional (bucco-lingual) reconstruction: at "
    "the crest at the mesial, central and distal points of the site (taper), and a few mm "
    "below the crest. Never from the panoramic reconstruction.\n"
    "  4. VERTICAL BONE HEIGHT on the cross-section, crest to the limiting structure: posterior "
    "mandible, the superior margin of the ID canal, and also the superior margin of the mental "
    "foramen if it lies within or near the site; posterior maxilla, the antral floor; anterior, "
    "the nasal floor / incisive canal.\n"
    "  5. CORTICAL PLATES: buccal and lingual (palatal) plate thickness; cancellous bone density "
    "described qualitatively only (no HU on CBCT).\n"
    "  6. RIDGE FORM AND ANGULATION (either jaw, both surfaces): a concavity / undercut can lie on "
    "the BUCCAL (labial) and/or the LINGUAL (palatal) aspect at any site — e.g. lingual "
    "submandibular fossa in the posterior mandible, lingual sublingual fossa anteriorly, buccal "
    "concavity of a resorbed mandibular or maxillary ridge, labial concavity in the anterior "
    "maxilla. The ridge-form placeholder is ONE options chip per site offering: no significant "
    "concavity / buccal concavity / lingual (palatal in the maxilla) concavity / buccal and "
    "lingual concavities — each with its level (crestal, mid-height, apical) and depth as a "
    "digit-free blank. Ridge angulation is described, not judged: ridge axis approximately "
    "vertical / inclined buccally / inclined lingually, relative to the expected crown position "
    "(never 'favourable' or 'unfavourable' — that is the surgeon's call). Risk phrases follow the "
    "surface stated: lingual -> lingual plate perforation (floor-of-mouth bleeding risk "
    "anteriorly); buccal -> buccal fenestration / dehiscence.\n"
    "  7. VITAL STRUCTURES: ID canal course, calibre and cortication; mental foramen, its distance "
    "from the lamina dura of EACH neighbouring tooth and an explicit statement whether it lies "
    "WITHIN the site's mesiodistal span; anterior loop (present / not identified, its length if "
    "present); accessory mental foramina; incisive canal and lingual foramina anteriorly; antral "
    "floor, septa, lateral-wall vessels and antral mucosa posteriorly; nasopalatine canal "
    "anteriorly.\n"
    "  8. NEIGHBOURING TEETH: periapical status AND periodontal bone level of each; a vertical "
    "defect is described on the surface FACING the site, with its depth from the CEJ.\n"
    "  9. RESTORATIVE SPACE: interarch space to the opposing dentition if it is in the FOV (else "
    "state it cannot be assessed on this volume); reconcile the crown size the referrer requests "
    "with the measured MD space (e.g. a molar-width crown requested for a premolar-width gap -> "
    "hedged must_check).\n"
    "  10. IMPLANT SIMULATION, only if the trainee states one (diameter x length): test the fit "
    "against the stated numbers. Needed: at least 1.5 mm bone buccal AND lingual at the narrowest "
    "crest width (width >= diameter + 3 mm), at least 1.5 mm to each neighbouring root (MD space "
    ">= diameter + 3 mm), and length at least 2 mm short of the ID canal / foramen superior "
    "margin. A shortfall -> a hedged 'consistency' correction or must_check naming the margin "
    "that is short. Never prescribe or suggest an implant size.\n"
    "  11. 'Comment:' is REQUIRED and answers the referral directly (e.g. depth and space): "
    "restate the stated MD, BL and height figures (a figure still blank is referred to in words, "
    "e.g. 'the dimensions given above', never as a second blank), the limiting structure, and "
    "the risks the stated findings support (mental foramen within the site; buccal or lingual undercut; "
    "vertical defect on a neighbour; antral proximity), hedged. Then both implant disclaimers "
    "verbatim. Final measurements along the insertion axis are the surgeon's.\n"
    "  Measurements the trainee gave keep their values and axis labels; if a measurement image "
    "or key-image caption is referenced, keep it."
)

ORTHOGNATHIC = (
    "ORTHOGNATHIC / DENTOFACIAL: assess skeletal bases and left-right symmetry (ramus, condylar and "
    "body height); TMJ condylar morphology and fossa position; surgically-relevant dentition and "
    "impactions (third molars, ectopic teeth in osteotomy paths); the bilateral ID canal course "
    "relative to the buccal cortex (split-osteotomy relevant — note thin/dehiscent lingual bone); "
    "airway/nasal only if in the FOV and asked. CBCT provides the SUBSTRATE — formal cephalometric "
    "analysis and functional airway assessment are separate steps; state this. Cephalometric angles "
    "are measured on a synthesised lateral cephalogram or via 3D landmarks, NOT off an arbitrary "
    "slice.\n"
    "  FOV CAVEAT — skeletal class is only assessable if the volume CAPTURES the cranial-base "
    "landmarks: SNA/SNB need sella AND nasion; the Wits appraisal needs the functional occlusal "
    "plane with A and B points. On a small-volume dentoalveolar CBCT these lie OUTSIDE the field of "
    "view, so cephalometric skeletal-class assessment is NOT possible — say so plainly and defer to "
    "a lateral cephalogram / large-FOV study.\n"
    "  Reference knowledge (settled normal ranges — teaching only, NEVER the patient's own value): "
    "SNA normal ~82 degrees; SNB normal ~80 degrees; ANB = SNA minus SNB, 2-4 degrees -> skeletal "
    "Class I, >4 -> Class II, <2 or negative -> Class III; the Wits appraisal corroborates when "
    "sella/nasion are atypical. How-to hints describe the method (identify S, N, A-point, B-point on "
    "the synthesised cephalogram; derive ANB) — never the patient's angle."
)

FRAMEWORKS = {
    'surgical': SURGICAL,
    'third_molar': THIRD_MOLAR,
    'canine': CANINE,
    'supernumerary': SUPERNUMERARY,
    'endodontic': ENDODONTIC,
    'lesion': LESION,
    'sinus': SINUS,
    'implant': IMPLANT,
    'orthognathic': ORTHOGNATHIC,
}

# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

_TRIGGERS = {
    'surgical': r'\b(extract\w*|remov\w*|surg\w*|coronectomy|exposure|expose|take out|'
                r'odontectomy|enucleat\w*|excis\w*|xla|xtn)\b',
    'third_molar': r'\b(third molars?|wisdom|(?:UR|UL|LR|LL)\s?8)\b',
    'canine': r'\bcanines?\b|\b(?:UR|UL|LR|LL)\s?3\b(?=[^.]{0,60}\b(unerupted|ectopic|impact\w*|'
              r'palatal\w*|buccal\w*|position\w*|resorp\w*)\b)',
    'supernumerary': r'\b(supernumerar\w*|mesioden\w*|odontome?s?|extra tooth|supplemental)\b',
    'endodontic': r'\b(endo\w*|root canal|rct|root[- ]fill\w*|retreat\w*|missed canal|mb2|'
                  r'periapical|apical|apex|apices|pdl|root fracture|fractur\w*|resorption|'
                  r'perforation|vertucci|post)\b',
    'lesion': r'\b(lesion|cyst\w*|radiolucen\w*|radiopa\w*|mass|swelling|expansion|tumou?r|'
              r'sclero\w*|bony island|enostosis|dysplasia|ground[- ]glass|lucen\w*|opacit\w*)\b',
    'sinus': r'\b(sinus\w*|antr\w*|oro-?antral|oac|mucosal thickening|retention cyst)\b',
    'implant': r'\b(implants?|ridge|bone (?:height|width|volume)|graft\w*|augment\w*|edentulous|'
               r'socket)\b',
    'orthognathic': r'\b(orthognathic|skeletal class|cephalometr\w*|bsso|le ?fort|asymmetr\w*|'
                    r'osteotomy|sna|snb|anb)\b',
}
_TRIGGER_RE = {k: re.compile(v, re.IGNORECASE) for k, v in _TRIGGERS.items()}

# Selection priority when trimming (most procedure-defining first).
_PRIORITY = ['orthognathic', 'implant', 'canine', 'supernumerary', 'third_molar', 'surgical',
             'endodontic', 'lesion', 'sinus']
MAX_FRAMEWORKS = 4


def select_frameworks(clinical_question='', draft=''):
    """Return the framework keys relevant to this case (clinical question weighted first)."""
    cq = clinical_question or ''
    text = cq + '\n' + (draft or '')
    hits = {k for k, rx in _TRIGGER_RE.items() if rx.search(cq)}
    # The draft can add frameworks, but only for terms that are strong case-type signals —
    # 'apical' or 'sinus' in a routine normal sentence should not pull in a framework.
    strong_in_draft = {'third_molar', 'canine', 'supernumerary', 'implant', 'orthognathic'}
    hits |= {k for k in strong_in_draft if _TRIGGER_RE[k].search(text)}
    if not cq.strip():
        # No question anywhere: let the draft drive everything.
        hits |= {k for k, rx in _TRIGGER_RE.items() if rx.search(text)}
    # An impacted / unerupted tooth is almost always referred for its removal or exposure.
    if ('third_molar' in hits or 'canine' in hits or 'supernumerary' in hits) and \
            re.search(r'\b(impact\w*|unerupted|ectopic|embedded|remov\w*|extract\w*)\b', text, re.I):
        hits.add('surgical')
    ordered = [k for k in _PRIORITY if k in hits]
    return ordered[:MAX_FRAMEWORKS]


_IMPLANT_PLANNING_RE = re.compile(r'\b(?:pre-?\s?)?implants?\b', re.IGNORECASE)
_EDENTULOUS_SITE_RE = re.compile(
    r'\b(?:edentulous|edentulism)\b|\b(?:UR|UL|LR|LL)\s?[1-8]\s+(?:site|space|gap|region|ridge)\b|'
    r'\b(?:UR|UL|LR|LL)\s?[1-8]\s+(?:is\s+)?(?:absent|missing)\b', re.IGNORECASE)
_PLANNING_MEASURE_RE = re.compile(
    r'\b(?:bucco-?lingual|bucco-?palatal|mesio-?distal|ridge (?:width|height)|bone (?:height|width|available)|'
    r'vertical (?:bone|height)|available bone)\b', re.IGNORECASE)


def implant_planning_mode(clinical_question='', draft=''):
    """Implant completion mode: the implant framework is selected AND the case is
    actually for implant planning: the word 'implant' in the question or draft, OR an
    edentulous/absent-tooth site described with ridge-planning measurements.
    'socket', 'ridge' or 'graft' alone (e.g. in a third-molar or lesion draft) does
    not switch it on."""
    keys = select_frameworks(clinical_question, draft)
    if 'implant' not in keys:
        return False
    text = (clinical_question or '') + '\n' + (draft or '')
    if _IMPLANT_PLANNING_RE.search(text):
        return True
    # No word 'implant' (e.g. no referral question and the draft never names it):
    # an edentulous / absent-tooth SITE described with ridge-planning measurements
    # is an implant work-up — unless the case is about an impacted or ectopic tooth.
    if keys and set(keys) & {'third_molar', 'canine', 'supernumerary'}:
        return False
    return bool(_EDENTULOUS_SITE_RE.search(text) and _PLANNING_MEASURE_RE.search(text))


def framework_section(clinical_question='', draft=''):
    """Text block for the user prompt: the frameworks that apply to this case, or a note."""
    keys = select_frameworks(clinical_question, draft)
    if not keys:
        return ("CASE-TYPE FRAMEWORK FOR THIS CASE: none recognised — apply the general rules; "
                "leave review.surgeon_checklist empty.\n")
    implant_mode = implant_planning_mode(clinical_question, draft)
    body = "\n\n".join(FRAMEWORKS[k] for k in keys)
    where = ("review.surgeon_checklist" if 'surgical' in keys
             else "review.must_check (short questions)")
    others = " for the OTHER frameworks below" if implant_mode and len(keys) > 1 else ""
    head = ("CASE-TYPE FRAMEWORK(S) FOR THIS CASE — a REVIEWER'S CHECKLIST, NOT A REPORT TEMPLATE"
            + (" (except IMPLANT PLANNING, see below)" if implant_mode else "") + ".\n"
            "Use it to judge the draft. Items the draft already covers: report them in house style.")
    if not implant_mode or len(keys) > 1:
        head += (" Items the draft does NOT mention" + others + ": ask about them in " + where +
                 " — do NOT write them into report_text and do NOT add placeholders for them. The "
                 "ONLY exception is a measurement or observation that the referral question "
                 "explicitly asks for (an adequacy question such as 'enough space / width / "
                 "height / depth', 'can an implant be placed' counts as asking for the "
                 "measurements)")
        head += (".\n" if implant_mode else
                 " — so when there is NO referral question, add NO placeholders at all (only the "
                 "two accept/remove lines).\n")
    else:
        head += "\n"
    if implant_mode:
        head += (
            "IMPLANT PLANNING COMPLETION MODE (overrides the questions-only rule and applies even "
            "with no referral question): the implant report must be complete. Build each site "
            "in the IMPLANT order below. Every item the draft does not state goes INTO "
            "report_text as a definite blank, never as a must_check question: a measurement as "
            "a digit-free blank carrying its own words, e.g. '[__ mm MD at crest]', '[__ mm BL "
            "central crest]', '[__ mm height to canal]' (no digits in the label; describe levels "
            "in words; every blank in the report a UNIQUE string, add the site if there are "
            "several sites); a categorical item as an 'options' blank listing each possible "
            "state (e.g. present / not identified; within / outside the site), never "
            "pre-chosen. Each blank gets a matching fill_in whose hint teaches the method: "
            "reconstruction/plane, the two landmarks, the axis label, the common pitfall, never "
            "a value. Blanks are not findings: never write a value, state or normal statement "
            "the trainee did not give. A structure outside the FOV or not relevant to this jaw "
            "region is omitted, not blanked (antrum items only in the maxilla; ID canal and "
            "mental foramen only in the mandible). Plausibility and arithmetic checks on the "
            "trainee's numbers follow VERIFICATION PASS class 6.\n")
    head += "Never describe a tooth, site or structure the trainee did not mention" + (
        " (implant checklist blanks excepted).\n\n" if implant_mode else ".\n\n")
    tail = "" if 'surgical' in keys else "\nThis is not a surgical referral: leave review.surgeon_checklist empty.\n"
    return head + body + "\n" + tail
