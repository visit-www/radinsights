# CBCT Smart Reporter — Dentoalveolar Module

*Last updated: 10 December 2026 (evening). Covers the December 2026 audit, the seven improvement phases and the real-case fixes that followed (all live in production).*

## 1. What it is

A specialised path inside the Smart Reporter for dentoalveolar Cone Beam CT reports. It finalises a trainee's draft in UK dentomaxillofacial house style (CT Dent / Cavendish Imaging style) and reviews it like a consultant — and like the operating surgeon who will read it.

**Switched on when** the "Dentoalveolar CBCT" checkbox is ticked, the modality is CBCT / cone beam, or the region is "Dental / Maxillofacial" (word-boundary match — "incidental" or "maxillofacial trauma" CT do **not** trigger it). Shared helper: `is_cbct_context()` in `ai_smart_reporter.py`.

## 2. Pipeline (one Finalize)

| Step | What happens | Where |
|---|---|---|
| 1 | Clinical question taken from the CQ field, or extracted from the pasted draft ("Questions for the Radiologist", "Clinical Indications", "Clinical details"…) and shown in the CQ bar | `cbct_validator.extract_clinical_question` |
| 2 | Case-type framework(s) selected (max 4) and sent with the draft as a *reviewer's checklist* | `cbct_frameworks.py` |
| 3 | Opus (finalize) / Sonnet (follow-ups) with the CBCT system prompt (prompt-cached) | `ai_smart_reporter.py` → `CBCT_ASSIST_SYSTEM_PROMPT`, `CBCT_ASSIST_PROMPT` |
| 4 | Response parsed; lean `review` block mapped onto insights | `_parse_assist_response` |
| 5 | Deterministic error-detection net runs on the draft **and** the output | `cbct_validator.apply_validation` |
| 6 | Report shown; Gemini second read runs in the background → "Second read ✓ / ⚠ n" badge; flags stay until the next report | `cbct_second_read.py`, `/api/smart-reporter/cbct-second-read` |
| 7 | Optional: trainee clicks **Fix with AI** → Claude turns each flag into a chip in the current text | `cbct_repair.py`, `/api/smart-reporter/cbct-repair` |

## 3. Report conventions (house style)

- Tooth notation UR/UL/LR/LL + 1-8 (deciduous A-E); FDI / Universal translated.
- Running prose, hedged register; per-site or per-tooth headings allowed for multi-site reports; trainee's key-image captions kept.
- Order: referral section (kept, if in the draft) → `[courtesy line]` → region imaged + absent teeth → findings → "No further finding of note." → optional `Comment:` → verbatim boilerplate → `[image disclaimer]`.
- **Comment risk wording:** one hedged phrase **per risk category** the stated features support, per tooth: nerve (ID canal signs; lingual nerve via the lingual plate), root form (curvature, dilaceration, hooked/comma apex, hypercementosis → surgical difficulty, root fracture, retained apex), adjacent tooth, lingual plate fracture / displacement, oroantral. Root curvature is described (level, direction, shape), never graded by an angle the trainee did not measure (only endodontic scales such as Schneider exist; none is validated for extraction). Never prescribes treatment; suspected malignancy → urgent referral / biopsy advised.
- **Correct, never delete:** a wrongly worded observation is re-worded, and its risk stays in the Comment. Removing an instruction to the clinician keeps the risk inside it.
- **The report speaks only to the referrer:** no text addressed to the trainee/reviewer ("should be confirmed", "if confirmed"), no instructions to clinicians ("the surgeon should…"), no em dashes (tooth labels take a colon).
- **Unanswered referral question** (e.g. "any crack?" when the draft is silent) → always an options chip, never a stated positive or negative finding.
- **Clinical-only properties** (patency, vitality, mobility, probing depth) cannot be judged on CBCT → terminology chip.
- Never invents findings, states, teeth or measurements; never changes a finding's category or certainty (a widened PDL stays a widened PDL); contradictions are offered as options, never resolved by the AI.

## 4. Output schema (CBCT only)

`report_text`, `fill_ins` (hints ≤ 30 words), `corrections` (substantive only: notation / terminology / anatomy / consistency / side), `answer` (only for a question asked, a referral assumption, or an unexplained change; ≤ 120 words), and `review`:

- `must_check` — ≤ 5 ranked questions shown as **"Check before signing"**
- `surgeon_checklist` — surgical referrals only; each item *stated* or *not stated* (a question). Every not-stated item carries **How to assess** (plane, landmarks; class definitions for classifications). Stated items fold away in the panel.
- `differentials` — ≤ 3, only when a lesion was described
- `teaching_point` — ≤ 2 sentences, from this case

Rule: **one place per point** — nothing is repeated across fields; a point with a chip appears only as that chip. Result: −41% output tokens vs the July prompt on the 8-case test set.

## 5. Case-type frameworks (`cbct_frameworks.py`)

Surgical (surgeon's checklist), third molar, ectopic canine, supernumerary / odontome, endodontic (Patel & Harvey content), jaw lesion, maxillary sinus / oroantral, implant planning (ordered 11-item per-site structure, see below), orthognathic (with the small-FOV skeletal-class caveat).

Selection: from the clinical question first; only strong case-type words from the draft. Items the draft doesn't mention become **questions**, never report placeholders — unless the referral asks for them. With no referral question there are no placeholders at all.

**Implant planning completion mode** (Dec 2026): when the implant framework is selected AND the question or draft says "implant" (`implant_planning_mode()`; "socket"/"ridge"/"graft" alone do not switch it on), every required implant item the draft omits goes INTO the report as a unique, digit-free labelled blank (`[__ mm MD at crest]`) or an options blank for categorical items, each with a method-only hint. Applies even with no referral question; other selected frameworks keep questions-only. Per-site order: healing; MD space at crest / mid-root / subocclusal level + root convergence; BL width mesial / central / distal crest + subcrestal (cross-section); height to ID canal / mental foramen / antral floor / nasal floor; cortical plates + qualitative density; ridge form, lingual undercut / buccal concavity; vital structures (mental foramen distance to each neighbour and whether WITHIN the site, anterior loop, accessory foramina, incisive / nasopalatine canals, antral septa, vessels, mucosa); neighbours' periapical + periodontal status (vertical defect on the site-facing surface, depth from CEJ); restorative space and requested crown size vs MD gap; stated implant simulation fit (>=1.5 mm buccal/lingual and to roots, >=2 mm above canal; never prescribes size); required Comment answering the referral + both disclaimers verbatim.

System-prompt additions: **site-facing direction rule** (neighbour findings described on the surface facing the site; wrong surface → options chip, facing surface first); **measurement plausibility** ranges + internal arithmetic (foramen distances + foramen ≈ MD gap; mid-root MD ≥ crest; BL follows taper) → 'consistency' correction, never changes the number; adequacy questions ("enough space", "good depth") count as measurement requests; **addendum mode** (reference original report date, "Please note that … (rather than …, which was a typographical error in the original report)", added measurements, signature; no full regeneration).

**Surgeon's checklist items:** angulation and depth; root number / form / divergence / fusion; dilaceration (level + direction relative to the path of removal — no angle threshold exists, never invented); hypercementosis; ankylosis signs; follicle / cyst / periapical lesion; dense bone separate from vs fused to the root (cementoblastoma; COD → infection / healing risk); buccal and lingual plates (lingual nerve); adjacent tooth (resorption, distal cervical caries); ID canal risk signs (contact, cortical interruption, narrowing, deflection, root darkening); mental foramen / anterior loop; antral floor and tuberosity (oroantral risk).

## 6. Error-detection net (three independent layers)

Principle: catch **classes** of error, never patch individual examples.

1. **Main AI** — mandatory claim-by-claim verification against 8 classes: direction, anatomical existence, identity / laterality, terminology (definition vs context), classification (closed tables only), measurement, internal logic (conflict only if both cannot be true of the **same tissue at the same site**; descriptors collected per root and tested pairwise), **modality visibility** (soft tissue such as nerves is not seen on CBCT → re-expressed as the bony correlate; a named-but-invisible structure → identity options of corticated structures, e.g. mylohyoid groove / bridged canal, accessory mandibular canal, nutrient canal, or 'no distinct structure').
2. **Deterministic validator** (`cbct_validator.py`, no AI) — a dental coordinate model checks any tooth-to-tooth direction (deciduous and midline included), structures in the wrong jaw (including tooth-less sentences in a single-jaw report), palatal vs lingual, tooth absent-then-described, clinical-question side/jaw mismatch, Vertucci type vs canal pattern (auto-corrected), axis-label count, digits inside placeholders, placeholders without chips. Impossible phrases become a chip offering each plausible reading + the original. Also: **reviewer- or clinician-directed sentences** → "Rewrite or remove" chip; **negative findings the draft never mentions** ("no fracture line identified") → "Not in your draft" chip ('rest normal' drafts and the house closing line excluded); tooth-label em dashes → colons. The referral section is never checked or chipped.
3. **Gemini second reader** (`cbct_second_read.py`) — independent model gets the draft + every output field; checks faithfulness to the draft (added **and dropped** observations/risks), direction, anatomy / visibility, laterality, terminology, classification (same tables), facts, measurement, logic (including false contradictions raised by the AI). ≤ 6 flags → amber warnings that persist until the next report.
4. **Fix with AI** (`cbct_repair.py`, trainee-triggered) — Sonnet returns patches; each flag becomes a chip in the CURRENT editor text (insert/remove line for a dropped risk, options for an invented or wrong statement). Patches apply only where the flagged text still exists; the validator then re-runs. Flags Claude judges not a problem stay visible with Claude's reason. ≈ $0.01 per click, 30/h/user.

Why two models: the writer (Claude, ~100 house rules) misses what a checker with one job (compare draft vs output) catches; detection and repair are split so the trainee always decides.

**Classification tables (copied, never recalled):** Vertucci I 1-1, II 2-1, III 1-2-1, IV 2-2, V 1-2, VI 2-1-2, VII 1-2-1-2, VIII 3-3; Winter; Pell & Gregory; Ericson & Kurol.

## 7. Other CBCT-aware paths

- **Quick Review (proofread, Haiku):** preserves house notation, dental abbreviations, hedging and directional terms.
- **Walkthrough tree:** dentomaxillofacial reading order, restorations/appliances step, dental incidentals, CBCT technique; max 10 steps; cached separately (`cbct-` slug).
- **Dictation (Groq Whisper):** dental vocabulary prompt when CBCT mode is on.
- **Report actions** (MDT / SBA / viva / emails): intentionally unchanged.

## 8. Models, cost, configuration

| Component | Model | Notes |
|---|---|---|
| Finalize / review | `claude-opus-4-6` | system prompt prompt-cached (~7k tokens; cache read 0.1×) |
| Follow-ups | `claude-sonnet-4-6` | |
| Proofread | `claude-haiku-4-5` | |
| Second read | `gemini-3.8-flash` → fallbacks | ≈ $0.006 per report (≈ $0.012 from 1 Jan 2027); env `GEMINI_SECOND_READ_MODELS` |
| Fix with AI | `claude-sonnet-4-6` | ≈ $0.01 per click |
| General CMV | `gemini-3.5-flash-lite` → `gemini-2.5-flash-lite` | env `GEMINI_CMV_MODELS` (`gemini-2.5-flash` retired 1 Dec 2026) |

- Gemini is on the **paid (prepay) tier**: if prepaid credit reaches $0, every key on the billing account returns HTTP 402 — the badge then shows "Second read unavailable: billing credits exhausted".
- The Gemini key is sent in the `x-goog-api-key` header (never the URL). **Rotate the key** if it may have appeared in logs before 10 Dec 2026.
- Second read: not counted against the SR quota; 60 per user per hour; server-side PII check before anything is sent to Gemini; logged as `cbct_second_read` (provider google).

## 9. Testing

- Unit tests (no API calls): `tests/test_cbct_validator.py`, `test_cbct_frameworks.py`, `test_cbct_second_read.py`, `test_cbct_detection.py`, `test_cbct_repair.py` — 78 tests; zero false positives on the 8 UK example reports.
- Live regression (opt-in, ~$1-2): `RUN_LIVE_CBCT=1 python3 -m pytest tests/test_cbct_live_regression.py --noconftest -s` — 10 anonymised synthetic drafts (one per error class, plus a visibility / correct-not-delete case and an unanswered-referral endo case). Run before shipping any prompt change.
- Never use real patient reports in tests.

## 10. Evidence base

Patel & Harvey, *Guidelines for reporting on CBCT scans* (Int Endod J); EADMFR basic principles / SEDENTEXCT (whole-volume reporting); AAOMR implant imaging position paper; Winter, Pell & Gregory, Ericson & Kurol classifications; White & Pharoah's *Oral Radiology*. Single-study thresholds are deliberately not used as rules.

## 11. Known limitations / follow-ups

- The AI's own claim-by-claim pass is an instruction, not a guarantee — the deterministic layer and Gemini are the safety nets.
- Gemini occasionally raises pedantic method flags.
- Haiku proofreading may still expand "MB2".
- Frontend panels (checklist, Check before signing, second-read badge, Fix with AI, CQ auto-fill, CBCT dictation) need a browser walk-through after each UI change; hard-refresh after a deploy.
- Extended thinking on the Opus Finalize call was trialled and rejected: a single call exceeded 240 s against the 300 s Vercel limit. Revisit only with a streaming Finalize.
- Rule collisions are the main remaining risk: fix new failures with precedence clauses on existing rules, not new rules.
