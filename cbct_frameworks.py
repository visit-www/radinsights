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
    "IMPLANT PLANNING — read the case as the IMPLANT SURGEON who will place the fixture. Per site "
    "they need: how much bone (height, width), how much space (mesiodistal, crown), what shape the "
    "ridge is, what limits the drill, and whether the neighbours are healthy. Report it as a "
    "compact block per site, in this order, with a run-in label per paragraph. CONTIGUOUS SITES "
    "(e.g. two adjacent missing teeth) share one block for the span: mesiodistal span, neighbours "
    "and shared anatomy are stated ONCE; height, width and ridge form are given per site.\n"
    "  1. 'Site:' healing — healed with bone infill / residual socket outline visible / retained "
    "root or residual disease / graft material. One options chip.\n"
    "  2. 'Bone available:' on the cross-sectional reconstruction at the planned implant "
    "position — CORE numbers, always present: vertical height from the crest to the limiting "
    "structure (posterior mandible: superior margin of the ID canal, and of the mental foramen "
    "if it lies within or next to the site; posterior maxilla: antral floor; anterior: nasal "
    "floor / incisive canal); buccolingual (BL) width at the crest; BL width at mid-height of the "
    "available bone. Mesial / distal BL widths only if the trainee gave them.\n"
    "  3. 'Space:' mesiodistal (MD) between the neighbouring teeth (or across the span) at the "
    "alveolar crest AND at the contact-point / height-of-contour level (the crown space). One "
    "options chip for the neighbours' roots: parallel to the site / tilted or tipping into the "
    "site (name the tooth) — a tilt is why the crown-level MD is smaller. Interarch space to the "
    "opposing dentition: a number, or 'not assessable on this volume' when the opposing teeth "
    "are outside the field of view. If the referrer asked for a crown size, compare it with the "
    "MD numbers in a hedged must_check (e.g. a molar-width crown asked for a premolar-width gap).\n"
    "  4. 'Ridge form:' three one-click chips — (a) shape: well-rounded ridge with adequate "
    "height and width / knife-edge ridge with reduced width / flat ridge with reduced height and "
    "width / depressed ridge with basal bone loss (Cawood & Howell III-VI, reference table); "
    "(b) concavity: no significant concavity / buccal concavity / lingual concavity (palatal in "
    "the maxilla) / buccal and lingual concavities — a concavity can be on EITHER surface in "
    "EITHER jaw (lingual submandibular fossa posteriorly and sublingual fossa anteriorly in the "
    "mandible; buccal concavity of a resorbed ridge; labial concavity in the anterior maxilla); "
    "(c) angulation: ridge axis approximately vertical / inclined buccally / inclined lingually "
    "relative to the expected crown position — described, never judged favourable or "
    "unfavourable.\n"
    "  5. 'Bone quality:' qualitative only, two chips — cortices: buccal and lingual cortices "
    "well defined / thin buccal cortex / thin lingual cortex / thin buccal and lingual cortices; "
    "cancellous bone: dense / moderately dense / sparse trabecular pattern (Lekholm & Zarb type "
    "only if the trainee used it; reference table). Never HU. Cortical thickness in mm only if "
    "the trainee measured it.\n"
    "  6. 'Adjacent anatomical structures:' only the structures of THIS jaw region. Posterior mandible: ID canal course "
    "and cortication; mental foramen relation to the site — mesial to the site / within the "
    "site / distal to the site, with its distance from the nearest site boundary as a number "
    "when it is within or within a few mm of the site; anterior loop — present / not "
    "identified; accessory mental foramen — present / not identified. Anterior mandible: "
    "lingual foramina / vascular canals and the sublingual fossa. Posterior maxilla: antral "
    "floor contour, septa (present / not identified), antral mucosa (normal / thickened), the "
    "posterior superior alveolar artery canal in the lateral wall (identified / not identified). "
    "Anterior maxilla: nasopalatine (incisive) canal relation to the site and labial plate.\n"
    "  7. 'Adjacent teeth:' one CHOICE chip per neighbour (not a number blank), written for "
    "its surface FACING the site "
    "— no periapical lesion and crestal bone level preserved / periodontal bone loss on the "
    "facing surface / periapical radiolucency; a tilt or root proximity is stated here. Depth "
    "of a defect only as the trainee measured it (from the CEJ).\n"
    "  8. IMPLANT SIMULATION, only if the trainee states one (diameter x length): test it "
    "against the stated numbers — width >= diameter + 3 mm (1.5 mm bone buccal and lingual), "
    "MD >= diameter + 3 mm (1.5 mm to each root), length <= height - 2 mm to the canal / "
    "foramen. A shortfall -> hedged 'consistency' correction or must_check naming the margin. "
    "Never prescribe or suggest an implant size, augmentation or technique.\n"
    "  9. 'Elsewhere in the volume:' every other finding the trainee described (collateral "
    "pathology, other teeth), each in one or two sentences, after the sites. If the referral "
    "asks about collateral pathology and the draft gives no sign the rest of the volume was "
    "reviewed, add one must_check question — never a statement.\n"
    "  10. 'Comment:' REQUIRED. First, ONE line per site that answers the referral: 'LR_ site: "
    "<height> to <limiting structure>, crest width <width>, MD <space>; the limiting dimension "
    "is <the smallest relative to need, in words>' (a figure still blank is referred to in "
    "words — 'as measured above' — never a second blank). Then the risks the stated findings "
    "support, hedged, one phrase each (foramen within or next to the site; buccal or lingual "
    "concavity -> perforation / fenestration risk; thin cortex; neighbour defect; antral "
    "proximity, septa or PSA artery; pathology at or next to the site — a lesion at a "
    "neighbour's apex, sclerosis or dysplasia in the ridge — as a hedged healing / "
    "osseointegration consideration). Then collateral findings in order of clinical urgency. "
    "State the limitation, never the remedy.\n"
    "  11. IMPLANT DISCLAIMERS (this report type only): after the Comment and before the image "
    "disclaimer, two ACCEPT/REMOVE placeholder lines, each a bracketed token with a matching "
    "'options' fill_in whose single option is the line without the brackets and whose hint is "
    "'Insert to include, or Remove to omit.'. Write the site(s) in words or notation, never a "
    "nested bracket: '[Some estimate bone measurements are shown in the <site(s)>, accurate bone "
    "measurements are to be confirmed by the referring clinician with respect to optimal implant "
    "planning in the designated site and angulation of interest.]' and '[It is suggested that the "
    "surgeon planning implant placement takes accurate measurements along the path of intended "
    "implant insertion using the appropriate software. The measurements given in the images below "
    "are for illustrative purposes.]'\n"
    "  Measurements the trainee gave keep their values and axis labels; key-image captions are "
    "kept."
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

GENIOPLASTY = (
    "GENIOPLASTY / ORTHOGNATHIC PRE-SURGICAL PLANNING (virtual surgical planning, VSP) — the "
    "trainee chose this report type. Read the case as the MAXILLOFACIAL SURGEON planning the "
    "osteotomy cuts: what can injure the patient or ruin the operation. This block REPLACES the "
    "house findings order: build report_text in the headed structure below, in this order. Keep "
    "the referral section (verbatim-in-content, as the draft gave it) and the courtesy line "
    "above it, and the image disclaimer placeholder at the end. NEVER copy example wording into "
    "the CLINICAL HISTORY or anywhere else: the history is the trainee's own (none -> no history "
    "section).\n"
    "  Headings (plain text, each on its own line): 'TECHNIQUE AND SCAN QUALITY:', 'FINDINGS:', "
    "'1. Maxilla and Le Fort I osteotomy zone:', '2. Mandible and genioplasty zone:', "
    "'3. Temporomandibular joints:', '4. Dentition, third molars and skeletal pattern:', "
    "'5. Upper airway and soft tissues (screen):', 'CONCLUSION:'. A section whose region is "
    "outside the field of view is one line saying so; nothing is blanked for it.\n"
    "  Items, with a run-in label each (one choice chip per bracket for an item the draft does "
    "not state; the states listed are the chip options):\n"
    "  TECHNIQUE: field of view and coverage — adequate / suboptimal with infraorbital rims, "
    "glenoid fossae or chin soft tissues clipped (name which); occlusion — teeth in occlusion / "
    "open bite / slight separation; head position — natural head position maintained / head "
    "tilted; image quality — diagnostic / beam-hardening artefact from orthodontic brackets or "
    "restorations; motion artefact — none / mild / severe.\n"
    "  1. MAXILLA: infraorbital foramina — symmetrical, not low-lying / low-lying foramen "
    "(R/L); maxillary sinus, right and left separately — clear / mucosal thickening (type the "
    "thickness after choosing) / retention cyst / opacified / fluid level; osteomeatal "
    "complexes — patent bilaterally / obstructed on the right / on the left; pterygoid plates "
    "and pterygomaxillary junctions — intact, no aberrant fusion / variant (describe); nasal "
    "septum — midline / deviated to the right / to the left (with or without spur); inferior "
    "turbinates — normal / hypertrophied; nasal floor — symmetrical / higher on the R/L; "
    "anterior maxillary bone over the root apices — adequate / thin, roots close to the nasal "
    "floor or pyriform rim; nasopalatine canal — normal size and position / dilated / close to "
    "the central incisor roots.\n"
    "  2. MANDIBLE: symphysis labial and lingual cortices — intact / thinned / breached; chin "
    "— symmetrical / deviated to the R/L (type the mm); genial tubercles and lingual foramina — "
    "unremarkable / prominent midline lingual canal or foramen (type the diameter); bone below "
    "the anterior root apices — NUMBER blank: vertical height from the incisor/canine apices to "
    "the inferior border [__ mm]; mental foramen, right and left — position: below the first premolar "
    "apex / between the premolar apices / below the second premolar apex / distal to the second "
    "premolar; anterior loop — not identified / "
    "present (type the mm it extends anterior to the foramen); ID canals — symmetrical and "
    "corticated / variant (lingual or buccal course, bifid canal: name the side); mandibular "
    "body and ramus — normal cortical and trabecular pattern / lesion or fracture (describe).\n"
    "  3. TMJs, right and left separately: condylar head — normal / flattening / osteophyte / "
    "subchondral sclerosis / erosion / bifid; glenoid fossa and articular eminence — smooth and "
    "well-corticated / degenerative change; joint space — normal, condyle concentric / narrowed "
    "superiorly / narrowed posteriorly. Condylar symmetry — symmetrical / R/L hypoplasia / R/L "
    "hyperplasia.\n"
    "  4. DENTITION AND SKELETAL PATTERN: skeletal relationship — ALWAYS this sentence with one "
    "chip: 'Sagittal skeletal relationship appears grossly [skeletal class] (visual assessment "
    "only; formal 3D cephalometric analysis deferred to the surgical/orthodontic team).' with "
    "options Class I / Class II / Class III. NEVER write SNA, SNB, ANB, Wits or any cephalometric "
    "angle or distance in report_text, even if the trainee measured one (move it to review."
    "must_check: 'Cephalometric values are left to the planning software; remove from the "
    "report?'). Vertical / transverse discrepancy — none evident / anterior open bite / "
    "crossbite / midline shift; orthodontic hardware, implants, restorations — present (name) / "
    "absent; third molars — absent / present (position, and whether near the osteotomy line or "
    "ID canal); other dental pathology — none / list.\n"
    "  5. AIRWAY AND SOFT TISSUES: pharyngeal airway — patent / narrowed retropalatal / "
    "narrowed retroglossal (only if visually striking); incidental findings — none / list "
    "(e.g. carotid calcification, stylohyoid ligament calcification, tonsilloliths).\n"
    "  CONCLUSION, numbered: 1 'Suitability for VSP:' coverage and positioning adequate / "
    "suboptimal (reason). 2 'Key surgical considerations:' one line each for Maxilla, "
    "Genioplasty, TMJs, summarising ONLY what the findings above state (a still-blank item is "
    "referred to as 'as above', never a second blank). 3 'Dental / incidental findings:' or "
    "'None requiring pre-operative attention' only when the findings support it. No 'No "
    "further finding of note.' line and no separate Comment in this report type.\n"
    "  Never pre-choose a state or write a normal the trainee did not give: every unstated item "
    "is a chip, every option a complete phrase with no digit and no '__'. Labels '<section> · "
    "<item>' (max 5 words); hints max 30 words on HOW to assess it (plane, landmark, pitfall), "
    "never a value. Hints may carry the surgical thresholds as teaching: about 5 mm of bone is "
    "usually wanted below the apices for the chin cut; a lingual canal over about 1.5-2 mm "
    "carries floor-of-mouth bleeding risk; a nasopalatine canal over about 4 mm is dilated. Do "
    "not put any cheat sheet, teaching text or thresholds in report_text. Flag in review.must_check "
    "(hedged, one line each) any stated finding among the four deal-breakers: an anterior loop "
    "near the chin cut, sinus fluid level or blocked OMC before Le Fort I, a prominent lingual "
    "canal, condylar erosion or resorption (relapse risk)."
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
    'genioplasty': GENIOPLASTY,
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


# The trainee's own answer to "Is this an implant planning report?" (button
# above the draft) decides the implant framework. Text is only used to check a
# "Yes" against the draft, and for old callers that send no answer (None).
# Planning words, strict: enough even next to an existing implant (e.g. a
# replacement). 'implant site' / 'for implant' are NOT here: they also appear in
# complication wording ("infection at the LL6 implant site").
_STRICT_PLANNING_RE = re.compile(
    r'\b(?:implant[- ]planning|planning\s+(?:for\s+)?(?:an?\s+)?implants?|pre-?\s?implant|'
    r'(?:proposed|planned|future|potential|replacement|new|further|additional)\s+implants?|'
    r'implant\s+(?:placement|work-?up|candidate)|graft\w*|augment\w*|sinus\s+lift)\b', re.IGNORECASE)
# Softer planning evidence: counts only when no existing implant is described.
_SOFT_PLANNING_RE = re.compile(
    r'\b(?:implants?\s+(?:site|space|assessment|position)|for\s+(?:an?\s+)?implants?|'
    r'ridge\s+(?:assessment|preservation|width|height|form)|edentulous|edentulism|'
    r'bone\s+(?:height|width|available|volume)|available\s+bone|bucco-?(?:lingual|palatal)\s+width|'
    r'mesio-?distal\s+(?:space|gap|width)|interarch)\b', re.IGNORECASE)
# A named site. Not "<tooth> region" (every draft opens with "LL5-LL7 region
# imaged") and not "<tooth> is absent" (routine: wisdom teeth, orthodontic
# extractions); an absent tooth counts only with ridge/bone wording above.
_PLANNING_SITE_RE = re.compile(
    r'\b(?:UR|UL|LR|LL)\s?[1-8]\s+(?:site|space|gap|ridge)\b', re.IGNORECASE)
_EXISTING_IMPLANT_RE = re.compile(
    r'\b(?:implants?\s+(?:in\s+situ|present|fixture|crown|abutment|retained|placed|fractured?|'
    r'fail\w*|loose|mobile|threads?)|existing\s+implants?|peri-?implant\w*|osseointegrat\w*|'
    r'(?:previous|prior|placed|failed|failing|fractured|loose|mobile|existing)\s+(?:dental\s+)?implants?|'
    r'implant\s+(?:failure|fracture|mobility|loss|complication\w*|infection)|'
    r'(?:UR|UL|LR|LL)\s?[1-8]\s+implant\b(?!\s+(?:site|space|planning|placement|position|assessment))|'
    r'fixture|abutment)\b', re.IGNORECASE)


def implant_planning_check(clinical_question='', draft=''):
    """When the trainee chose 'implant planning', does the draft describe a site
    planned for an implant? Returns (ok, notice). ok=False -> the implant
    framework is NOT applied and notice says why, for the trainee.
    Next to an existing implant only an explicit planning phrase counts."""
    text = (clinical_question or '') + '\n' + (draft or '')
    if _STRICT_PLANNING_RE.search(text):
        return True, ''
    existing = bool(_EXISTING_IMPLANT_RE.search(text))
    if not existing and (_SOFT_PLANNING_RE.search(text) or _PLANNING_SITE_RE.search(text)):
        return True, ''
    if existing:
        return False, ("You selected implant planning, but this draft describes an existing implant "
                       "(and its findings or complications), not a site planned for one. The "
                       "implant planning framework was NOT applied; the report was reviewed with "
                       "the checks that fit the case.")
    return False, ("You selected implant planning, but this draft does not describe a site planned "
                   "for an implant (no edentulous or absent-tooth site, ridge or bone "
                   "measurements). The implant planning framework was NOT applied.")


def implant_framework_applies(clinical_question='', draft='', implant=None):
    """The IMPLANT block (and its disclaimers) belongs to this case. implant=
    True/False is the trainee's (checked) answer and decides; None (no answer
    sent) falls back to the text: implant planning mode, or a referral that
    itself asks about the ridge / graft / bone."""
    if implant is not None:
        return bool(implant)
    if 'implant' not in select_frameworks(clinical_question, draft):
        return False
    return implant_planning_mode(clinical_question, draft) or \
        bool(_TRIGGER_RE['implant'].search(clinical_question or ''))


# Genioplasty / orthognathic planning is also the trainee's choice (report-type
# bar above the draft). A "Genioplasty" pick is checked against the draft: a
# draft with no orthognathic / chin / surgical-planning wording gets the
# template NOT applied and a notice.
_GENIO_RE = re.compile(
    r'\b(?:genioplast\w*|orthognathic|le\s?fort|bsso|bimax\w*|sagittal\s+split|'
    r'(?:maxillary|mandibular|chin|segmental)\s+osteotom\w*|'
    r'virtual\s+surgical\s+planning|vsp|chin\s+(?:surgery|advancement|reduction|deviat\w*|asymmetr\w*)|'
    r'mentoplast\w*|skeletal\s+(?:class|pattern|relationship|discrepanc\w*)|'
    r'(?:skeletal|angle\W?s?|malocclusion)\s+class\s+(?:i{1,3}|[123])\b|class\s+(?:i{1,3}|[123])\s+(?:skeletal|malocclusion)|'
    r'retrognath\w*|prognath\w*|micrognath\w*|mandibular\s+(?:advancement|setback|asymmetr\w*)|'
    r'maxillary\s+(?:advancement|impaction)|dentofacial|facial\s+asymmetr\w*|'
    r'genial\s+tubercl\w*|cephalometr\w*|anterior\s+open\s+bite)', re.IGNORECASE)


def genioplasty_check(clinical_question='', draft=''):
    """When the trainee chose genioplasty planning, does the case read as one?
    Returns (ok, notice)."""
    text = (clinical_question or '') + '\n' + (draft or '')
    if _GENIO_RE.search(text):
        return True, ''
    return False, ("You selected genioplasty planning, but this draft has no genioplasty, "
                   "orthognathic or surgical-planning wording (chin, osteotomy, skeletal "
                   "pattern, VSP). The genioplasty template was NOT applied; the report was "
                   "reviewed with the checks that fit the case.")


def framework_section(clinical_question='', draft='', implant=None, report_type=None):
    """Text block for the user prompt: the frameworks that apply to this case, or a note.
    implant=True/False (the trainee's checked answer) forces the IMPLANT block in or out.
    report_type='genioplasty' (checked choice) sends ONLY the genioplasty template."""
    if report_type == 'genioplasty':
        return ("CASE-TYPE FRAMEWORK FOR THIS CASE — GENIOPLASTY PLANNING COMPLETION MODE: a "
                "REPORT TEMPLATE, not only a checklist. It overrides the house findings order, "
                "the 'No further finding of note' and Comment rules, and the questions-only rule "
                "for placeholders: every template item the draft does not state goes INTO "
                "report_text as a choice chip (or a number blank where marked), never as a "
                "must_check question. Items the draft states are written in house style with the "
                "trainee's own values. Never describe a tooth or structure with a finding the "
                "trainee did not give (template chips excepted).\n\n"
                + FRAMEWORKS['genioplasty'] + "\n\nLeave review.surgeon_checklist empty.\n")
    keys = select_frameworks(clinical_question, draft)
    if implant is True and 'implant' not in keys:
        keys = [k for k in _PRIORITY if k in set(keys) | {'implant'}][:MAX_FRAMEWORKS]
        if 'implant' not in keys:
            keys = (['implant'] + keys)[:MAX_FRAMEWORKS]
    implant_mode = implant_planning_mode(clinical_question, draft) if implant is None else bool(implant)
    # 'socket', 'ridge', 'healed' etc. in a draft about another question (endo,
    # third molar) pull in 'implant' without implant planning. Sending the
    # IMPLANT block then made the model announce that it "does not apply".
    # Keep it only in implant mode or when the referral itself asks about the
    # ridge / graft / bone (e.g. "ridge augmentation assessment").
    if 'implant' in keys and not implant_framework_applies(clinical_question, draft, implant):
        keys = [k for k in keys if k != 'implant']
    if not keys:
        return ("CASE-TYPE FRAMEWORK FOR THIS CASE: none; apply the general rules only and "
                "leave review.surgeon_checklist empty.\n")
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
            "with no referral question): the implant report must be complete AND quick to "
            "finish. Build each site in the IMPLANT order below. An item the draft does not state "
            "goes INTO report_text as a blank, never as a must_check question:\n"
            "  * NUMBER blank: the words stay outside the bracket and the blank carries a short "
            "unique label, e.g. 'vertical height to the superior margin of the ID canal [__ mm "
            "height, LR_ site]' (no digits in the label; levels in words). Its fill_in is type "
            "'options' with ONE option, 'not measured' (for interarch space: 'not assessable on "
            "this volume') — the trainee types the number or clicks that option.\n"
            "  * BRACKET TEXT IS A SHORT LABEL ONLY (max 6 words, unique), e.g. '[LR_ ridge shape]', "
            "'[LR_ concavity]', '[mental foramen relation]' — the possible states go ONLY in the "
            "fill_in options, NEVER inside the bracket, so the report reads cleanly before it is "
            "filled. The label sits where the finding will read naturally once inserted "
            "('Ridge form: [LR_ ridge shape]; [LR_ concavity]; [LR_ ridge angulation].').\n"
            "  * CHOICE blank: one 'options' chip listing each possible state as a complete, "
            "ready-to-insert phrase. Options NEVER contain a blank ('__') or a digit; if a state "
            "needs a number (e.g. anterior loop length), the hint says to type it after choosing.\n"
            "  * STATED MEANS STATED, IN ANY WORDING: coverage is by MEANING, not by matching the "
            "checklist words. Any statement about an item's subject covers that item — a healing "
            "state, a width at any level below the crest, a root tilt or alignment, a neighbour's "
            "surface status, a cortex or density description — and gets NO blank, not inside the "
            "sentence and not beside it. A measurement given without part of its definition (e.g. a "
            "height without its end point, a width without its level) is never re-measured: add "
            "only a short choice chip for the missing part next to the value.\n"
            "  * Never pre-choose a state, never state a value or a normal finding the trainee did "
            "not give. A structure outside the FOV or not in this jaw region is omitted, not "
            "blanked. Only the items listed in the IMPLANT block are blanked — nothing extra.\n"
            "  * Plain wording: never 'is stated to', 'reported as', 'should be confirmed', 'to be verified' or "
            "other reviewer phrasing (doubts go to must_check) — "
            "write the finding as the radiologist's own.\n"
            "  * fill_ins in report order; label = '<site> · <item>' (max 5 words); hint = the "
            "method in max 30 words (reconstruction, the two landmarks, the pitfall), never a "
            "value.\n"
            "  * Keep it lean: about 12 blanks for a single site; shared items appear once for "
            "contiguous sites. Plausibility and arithmetic checks on the trainee's numbers follow "
            "VERIFICATION PASS class 6.\n")
    head += "Never describe a tooth, site or structure the trainee did not mention" + (
        " (implant checklist blanks excepted).\n\n" if implant_mode else ".\n\n")
    tail = "" if 'surgical' in keys else "\nLeave review.surgeon_checklist empty.\n"
    return head + body + "\n" + tail
