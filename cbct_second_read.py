"""
CBCT second reader — independent Gemini check of a finalised CBCT report.

Why a separate module (not gemini_verify.verify_content):
  * verify_content is a NUMERIC fact-checker fed only the answer and the
    teaching point; it never sees the report, so faithfulness, direction,
    classification and terminology errors in report_text were invisible.
  * This reader gets the trainee's DRAFT plus EVERY AI output field and
    checks them against the same error classes as the main prompt and the
    deterministic validator — so two different models look at each claim.

It runs from its own endpoint AFTER the report is on screen (background),
so it adds no wait and stays outside the ai-assist 300 s budget.
"""
import json
import logging
import re
import time

import requests

import os

from gemini_verify import GEMINI_BASE_URL, _get_gemini_key

# Clinical second reading needs the strongest Flash model. gemini-2.5-flash was
# retired 1 Dec 2026 and now silently routes to gemini-3.5-flash-lite.
# Override with GEMINI_SECOND_READ_MODELS="model-a,model-b".
_DEFAULT_MODELS = 'gemini-3.8-flash,gemini-3.5-flash-lite,gemini-2.5-flash-lite'


def _models():
    raw = os.environ.get('GEMINI_SECOND_READ_MODELS') or _DEFAULT_MODELS
    return [m.strip() for m in raw.split(',') if m.strip()]

logger = logging.getLogger(__name__)

MAX_FLAGS = 6

SYSTEM_PROMPT = """You are an independent second reader: a UK Specialist in Dental and Maxillofacial Radiology checking a CBCT report that another AI produced from a trainee's draft. You cannot see the images. Your job is to find errors, not to rewrite the report.

DENTAL CONVENTIONS (these are CORRECT — never flag them):
- Tooth notation is quadrant + number: UR, UL, LR, LL followed by 1-8 (permanent) or A-E (deciduous). Mesial = towards the midline along the arch; within a quadrant a lower number is mesial; the midline lies between the two 1s. Palatal applies to the maxilla, lingual to the mandible.
- 'ID canal' / IDC = inferior dental canal. UK spelling. Hedged wording ('may represent', 'appears') is house style.
- Bracketed text such as [__ mm] or [option] is a placeholder for the trainee to complete — not an error.
- Boilerplate disclaimers (images not to scale; implant measurements illustrative) are correct.

CLASSIFICATION TABLES (the only correct mappings):
- Vertucci: I 1-1; II 2-1; III 1-2-1; IV 2-2; V 1-2; VI 2-1-2; VII 1-2-1-2; VIII 3-3.
- Winter: vertical, mesio-angular, disto-angular, horizontal, bucco-/linguo-angular, inverted.
- Pell & Gregory: Class I/II/III = ramus space >= / < third-molar crown width / tooth mostly within ramus; Position A/B/C = at or above occlusal plane / between occlusal plane and second-molar cervical line / below cervical line.
- Ericson & Kurol resorption: none; slight (up to half dentine thickness to pulp); moderate (midway to pulp or more, pulp covered); severe (pulp exposed).

CHECK EVERY STATEMENT in the FINAL REPORT and the AI's other fields against these classes:
1. FAITHFULNESS — every statement about the images must trace to the trainee's DRAFT. Flag any finding, tooth, measurement, state (normal/absent/intact/restored), classification label, or risk the draft did not contain; and any finding converted into a different finding (e.g. a widened space turned into a lesion, contact turned into resorption, 'possible' turned into 'definite' or the reverse). Also flag the reverse: an observation, relationship or surgical risk in the draft that is MISSING from the final report (a wrongly worded observation must be re-worded, not deleted).
2. DIRECTION / SPATIAL — directional terms consistent with the tooth numbering, jaw and side.
3. ANATOMY / VISIBILITY — named structures exist at that site, jaw and dentition stage; soft-tissue structures (nerves, vessels, muscle) are not resolved on CBCT, so only their bony canal, groove, foramen or cortex can be described.
4. IDENTITY / LATERALITY — same tooth keeps the same number; side/quadrant matches the clinical question; an absent tooth is not described.
5. TERMINOLOGY — each technical term fits its textbook definition in context.
6. CLASSIFICATION — any class/type/grade matches the described pattern per the tables above.
7. FACTS — any stated fact, normal range, threshold, prevalence or guideline claim (in the report, answer, hints or teaching point) is correct.
8. MEASUREMENT — values and axis labels unchanged from the draft; no invented numbers.
9. INTERNAL LOGIC — no mutually exclusive findings (two statements conflict only if both cannot be true of the SAME tissue at the SAME site; statements about different tissues, e.g. bone vs root, do not conflict). Also flag a correction or contradiction the AI raised that is not actually a contradiction. Comment agrees with findings and answers the clinical question. Includes a stated density that cannot fit the stated entity (e.g. a cyst called radiopaque, an enostosis called radiolucent); a lucent rim, sclerotic margin or mixed-density lesion is not a conflict.

Only flag real problems you are confident about. Do not flag style, wording preferences, or things that are merely brief. If there are no problems, return an empty list.

Return ONLY JSON:
{"flags": [{"class": "faithfulness|direction|anatomy|laterality|terminology|classification|facts|measurement|logic", "severity": "high|medium", "statement": "the exact phrase from the report or field", "issue": "one sentence: what is wrong and why", "suggestion": "one short correction, or 'check the images'"}]}
At most """ + str(MAX_FLAGS) + """ flags, most important first."""


def _clip(s, n):
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False)
    return s[:n]


def build_user_prompt(draft, report_text, clinical_question='', answer='',
                      corrections=None, fill_ins=None, insights=None):
    parts = [
        "CLINICAL QUESTION:\n" + (_clip(clinical_question, 1500) or '(none given)'),
        "TRAINEE'S DRAFT (the only source of image observations):\n" + _clip(draft, 12000),
        "FINAL REPORT (produced by the AI):\n" + _clip(report_text, 12000),
    ]
    if answer:
        parts.append("AI ANSWER TO TRAINEE:\n" + _clip(answer, 3000))
    if corrections:
        parts.append("AI CORRECTIONS:\n" + _clip(corrections, 3000))
    if fill_ins:
        hints = [{'placeholder': f.get('placeholder'), 'options': f.get('options'),
                  'hint': f.get('hint')} for f in fill_ins if isinstance(f, dict)]
        parts.append("AI FILL-IN PLACEHOLDERS AND HINTS:\n" + _clip(hints, 4000))
    if insights:
        parts.append("AI INSIGHTS / TEACHING:\n" + _clip(insights, 4000))
    return "\n\n".join(parts)


def _parse_flags(text):
    text = (text or '').strip()
    text = re.sub(r'^```(?:json)?|```$', '', text, flags=re.MULTILINE).strip()
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        m = re.search(r'\{.*\}', text, re.DOTALL)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except (ValueError, TypeError):
            return []
    flags = data.get('flags', []) if isinstance(data, dict) else data
    out = []
    for f in flags if isinstance(flags, list) else []:
        if not isinstance(f, dict) or not f.get('issue'):
            continue
        out.append({
            'class': str(f.get('class', 'check'))[:30],
            'severity': 'high' if str(f.get('severity', '')).lower() == 'high' else 'medium',
            'statement': str(f.get('statement', ''))[:300],
            'issue': str(f['issue'])[:400],
            'suggestion': str(f.get('suggestion', ''))[:300],
        })
    out.sort(key=lambda x: 0 if x['severity'] == 'high' else 1)
    return out[:MAX_FLAGS]


def second_read(draft, report_text, clinical_question='', answer='',
                corrections=None, fill_ins=None, insights=None, timeout=45):
    """Run the Gemini second read. Never raises.

    Returns dict: status ('ok'|'error'|'unavailable'), flags[], model,
    input_tokens, output_tokens, elapsed_ms, error.
    """
    start = time.time()
    api_key = _get_gemini_key()
    if not api_key:
        return {'status': 'unavailable', 'flags': [], 'error': 'GEMINI_API_KEY not set',
                'model': None, 'input_tokens': 0, 'output_tokens': 0, 'elapsed_ms': 0}

    payload = {
        'contents': [{'role': 'user', 'parts': [{'text': build_user_prompt(
            draft, report_text, clinical_question, answer, corrections, fill_ins, insights)}]}],
        'systemInstruction': {'parts': [{'text': SYSTEM_PROMPT}]},
        'generationConfig': {'temperature': 0.1, 'maxOutputTokens': 4096,
                             'responseMimeType': 'application/json'},
    }
    last_error = None
    for model_name in _models():
        try:
            resp = requests.post(f'{GEMINI_BASE_URL}/{model_name}:generateContent',
                                 json=payload, timeout=timeout,
                                 headers={'Content-Type': 'application/json',
                                          'x-goog-api-key': api_key})
            if resp.status_code in (429, 503):
                last_error = f'{model_name}: {resp.status_code}'
                logger.warning("CBCT second read: %s returned %d, trying fallback",
                               model_name, resp.status_code)
                continue
            if resp.status_code >= 400:
                # 402 = prepaid credits exhausted, 401/403 = key problem: same for
                # every model on the project, so don't try the fallback.
                last_error = (f'Gemini HTTP {resp.status_code}'
                              + (' (billing credits exhausted)' if resp.status_code == 402 else ''))
                logger.error("CBCT second read: %s returned HTTP %d", model_name, resp.status_code)
                if resp.status_code in (401, 402, 403):
                    break
                continue
            data = resp.json()
            text = ''.join(p.get('text', '') for c in data.get('candidates', [])[:1]
                           for p in c.get('content', {}).get('parts', []))
            usage = data.get('usageMetadata', {}) or {}
            return {
                'status': 'ok', 'flags': _parse_flags(text), 'model': model_name,
                'input_tokens': usage.get('promptTokenCount', 0),
                'output_tokens': usage.get('candidatesTokenCount', 0),
                'elapsed_ms': int((time.time() - start) * 1000), 'error': None,
            }
        except requests.exceptions.RequestException as exc:
            # Log the class only: request exceptions embed the URL, which carries the key.
            last_error = f'{model_name}: {exc.__class__.__name__}'
            logger.warning("CBCT second read: %s failed: %s", model_name, exc.__class__.__name__)
        except (ValueError, KeyError) as exc:
            last_error = f'{model_name}: bad response'
            logger.warning("CBCT second read: %s bad response: %s", model_name, exc)
    return {'status': 'error', 'flags': [], 'model': None, 'error': last_error,
            'input_tokens': 0, 'output_tokens': 0,
            'elapsed_ms': int((time.time() - start) * 1000)}
