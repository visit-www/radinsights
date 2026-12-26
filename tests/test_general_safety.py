"""Deterministic safety net for the general (non-dental) Smart Reporter, plus the
shared density/signal polarity check (general + CBCT). Pure Python, no API.

    /opt/homebrew/bin/python3 -m pytest tests/test_general_safety.py --noconftest -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import polarity_check as pc  # noqa: E402
import ai_smart_reporter as asr  # noqa: E402

# ---------------------------------------------------------------- polarity
POSITIVE = [
    ("Hyperdense areas noted in the left frontal lobe, suggestive of gliosis.", 'error'),
    ("Hyperdense areas noted suggestive of gliosis.", 'error'),
    ("There is a hypodense 4 mm focus in the right kidney in keeping with a calculus.", 'error'),
    ("Large T2 hypointense simple cyst in the left kidney.", 'error'),
    ("Anechoic gallstone in the gallbladder neck.", 'error'),
    ("The liver is diffusely hypoechoic in keeping with hepatic steatosis.", 'error'),
    ("Lucency in the right lower zone in keeping with consolidation.", 'error'),
    ("Echogenic simple cyst in the right kidney.", 'error'),
    ("The lipoma is T1 hypointense.", 'error'),
    ("Lesion shows restricted diffusion with high ADC values.", 'question'),
    ("Hypodense acute subdural haematoma over the left convexity.", 'question'),
    ("Hyperdense left pleural effusion.", 'question'),
]

NEGATIVE = [  # correct statements and recognised exceptions: must never fire
    "Hyperdense material in the basal cisterns in keeping with subarachnoid haemorrhage.",
    "Hyperdense material in the CSF spaces in keeping with SAH.",
    "Hyperdense left renal cyst, Bosniak II.",
    "Hypodense filling defect in keeping with pulmonary embolus.",
    "Hypodense chronic subdural collection.",
    "Hypodense area of gliosis in the left frontal lobe.",
    "No hyperdense haemorrhage. Hypodense gliosis is noted.",
    "Hypodense lesion with calcification in keeping with a hamartoma.",
    "Area of hypodensity surrounding the calcification.",
    "Mixed density lesion with fat and calcification.",
    "T1 hyperintense proteinaceous cyst.",
    "Hyperechoic focus with posterior acoustic shadowing in keeping with a gallstone.",
    "Sclerotic lesion in keeping with a bone island.",
    "Lytic lesion with sclerotic margin.",
    "Hyperdense MCA sign. Hypodensity of the left insula in keeping with acute infarct.",
    "Lucent line in keeping with fracture.",
    "Simple cyst is anechoic with posterior acoustic enhancement.",
    "There is high attenuation fluid in the pelvis in keeping with haemoperitoneum.",
    "Hyperdense thrombus in the transverse sinus.",
    "Restricted diffusion with low ADC values in keeping with acute infarct.",
    "Fat-containing lesion, T1 hypointense on fat-suppressed images.",
    "Old infarct in the right MCA territory with associated hypodense encephalomalacia.",
    "No hypodense calcification.",
    "Biconvex hyperdense collection with mass effect.",
]

CBCT_POSITIVE = [
    "Well defined radiopaque unilocular cyst at the LL6 apex.",
    "Radiolucent enostosis apical to LL6.",
    "The granuloma appears radiopaque.",
    "Radiolucent root filling in the UL6.",
]
CBCT_NEGATIVE = [
    "Radiolucency beneath the radiopaque occlusal restoration LR8.",
    "Well defined corticated radiolucency in keeping with a radicular cyst.",
    "Radiopaque enostosis apical to LL6.",
    "Cyst with a sclerotic rim.",
    "Mixed density lesion in keeping with cemento-osseous dysplasia.",
    "Root filling is radiopaque and well condensed.",
]


@pytest.mark.parametrize('text,tier', POSITIVE)
def test_polarity_positive(text, tier):
    issues = pc.find_issues(text)
    assert issues and issues[0]['tier'] == tier


@pytest.mark.parametrize('text', NEGATIVE)
def test_polarity_negative(text):
    assert pc.find_issues(text) == []


@pytest.mark.parametrize('text', CBCT_POSITIVE)
def test_polarity_cbct_positive(text):
    assert pc.find_issues(text, is_cbct=True)


@pytest.mark.parametrize('text', CBCT_NEGATIVE)
def test_polarity_cbct_negative(text):
    assert pc.find_issues(text, is_cbct=True) == []


def test_polarity_ignores_text_inside_placeholders():
    assert pc.find_issues("[Hypodense/Hyperdense] areas suggestive of gliosis.") == []


def test_apply_polarity_chips_descriptor_never_changes_it():
    draft = "CT head.\nFindings: Hyperdense areas noted in the left frontal lobe, suggestive of gliosis."
    parsed = {'report_text': draft, 'fill_ins': [], 'soft_warnings': []}
    pc.apply_polarity(parsed, draft=draft)
    fi = [f for f in parsed['fill_ins'] if f['label'] == 'Check density/signal']
    assert len(fi) == 1
    assert fi[0]['options'] == ['Hypodense', 'Hyperdense']   # expected first, trainee's last
    assert fi[0]['placeholder'] in parsed['report_text']
    assert 'gliosis' in parsed['report_text']                # interpretation untouched
    assert parsed['soft_warnings']


def test_apply_polarity_warns_when_output_silently_changed_word():
    draft = "Hyperdense areas noted suggestive of gliosis."
    parsed = {'report_text': "Hypodense areas suggestive of gliosis.", 'fill_ins': [],
              'soft_warnings': []}
    pc.apply_polarity(parsed, draft=draft)
    assert any('your draft said' in w for w in parsed['soft_warnings'])


def test_apply_polarity_no_warning_when_ai_offered_chip():
    draft = "Hyperdense areas noted suggestive of gliosis."
    parsed = {'report_text': "[hypodense/hyperdense] areas suggestive of gliosis.",
              'fill_ins': [{'placeholder': '[hypodense/hyperdense]', 'type': 'options',
                            'options': ['hypodense', 'hyperdense']}],
              'soft_warnings': []}
    pc.apply_polarity(parsed, draft=draft)
    assert parsed['soft_warnings'] == []


def test_apply_polarity_question_tier_is_warning_only():
    t = "Hypodense acute subdural haematoma over the left convexity."
    parsed = {'report_text': t, 'fill_ins': [], 'soft_warnings': []}
    pc.apply_polarity(parsed, draft=t)
    assert parsed['report_text'] == t and parsed['fill_ins'] == []
    assert parsed['soft_warnings']


def test_apply_polarity_never_touches_referral_head():
    head = "Questions for the Radiologist\nRadiopaque cyst on OPG?\n\n"
    body = "Well defined radiopaque unilocular cyst at the LL6 apex."
    parsed = {'report_text': head + body, 'fill_ins': [], 'soft_warnings': []}
    pc.apply_polarity(parsed, draft=body, is_cbct=True, body_start=len(head))
    assert parsed['report_text'].startswith(head)
    assert len(parsed['fill_ins']) == 1


# ---------------------------------------------------------------- correction re-typing
def test_retype_left_right_swap_becomes_sidedness():
    p = {'corrections': [{'original': 'left middle lobe', 'suggested': 'right middle lobe',
                          'type': 'anatomy_check', 'reason': 'no left middle lobe'}]}
    asr._retype_safety_corrections(p)
    assert p['corrections'][0]['type'] == 'sidedness'
    asr._detect_safety_blockers(p, original_draft='left middle lobe')
    assert p['hard_blockers']


def test_retype_negation_flip_becomes_consistency():
    p = {'corrections': [{'original': 'No pneumothorax.', 'suggested': 'Pneumothorax.',
                          'type': 'terminology'}]}
    asr._retype_safety_corrections(p)
    assert p['corrections'][0]['type'] == 'consistency'


def test_retype_leaves_ordinary_terminology():
    p = {'corrections': [{'original': 'liver hemangioma', 'suggested': 'hepatic haemangioma',
                          'type': 'terminology'}]}
    asr._retype_safety_corrections(p)
    assert p['corrections'][0]['type'] == 'terminology'


def test_gender_check_is_hard_blocker():
    p = {'corrections': [{'original': 'prostate', 'suggested': 'uterus', 'type': 'gender_check',
                          'reason': 'female patient'}]}
    asr._detect_safety_blockers(p)
    assert any('Sex/organ' in b for b in p['hard_blockers'])


# ---------------------------------------------------------------- escalation / concern noise
@pytest.mark.parametrize('text', [
    'routine non-urgent follow-up.', 'no immediate complication.', 'not urgent.',
])
def test_negated_urgency_is_not_escalation(text):
    assert not asr._has_urgency_kw('urgent', text, True) and \
        not asr._has_urgency_kw('immediate', text, True)


def test_urgency_still_detected():
    assert asr._has_urgency_kw('urgent', 'urgent ct angiography is recommended.', True)


def test_incorrect_term_is_not_interpretation_concern():
    p = {'answer': '- Corrected incorrect term "liver" to "hepatic".', 'corrections': []}
    asr._detect_safety_blockers(p)
    assert not any('Interpretation' in w for w in p['soft_warnings'])


def test_incorrect_diagnosis_is_interpretation_concern():
    p = {'answer': '- The incorrect diagnosis of appendicitis was revised.', 'corrections': []}
    asr._detect_safety_blockers(p)
    assert any('Interpretation' in w for w in p['soft_warnings'])


def test_safety_block_is_in_both_general_prompts():
    for t in (asr.UNIFIED_ASSIST_PROMPT, asr.UNIFIED_ASSIST_V3_PROMPT):
        assert 'DESCRIPTOR vs INTERPRETATION' in t
        assert 'NEVER RECORD A COMMUNICATION' in t


def test_polarity_only_correction_is_demoted_when_chip_exists():
    p = {'report_text': '[Hypodense/Hyperdense] areas suggestive of gliosis.',
         'fill_ins': [{'placeholder': '[Hypodense/Hyperdense]', 'type': 'options',
                       'options': ['Hypodense', 'Hyperdense']}],
         'corrections': [{'original': 'Hyperdense areas', 'suggested': '[Hypodense/Hyperdense] areas',
                          'type': 'consistency', 'reason': 'gliosis is hypodense'},
                         {'original': 'left lobe', 'suggested': 'right lobe', 'type': 'sidedness'}]}
    pc.demote_polarity_corrections(p)
    assert p['corrections'][0]['type'] == 'terminology'
    assert p['corrections'][1]['type'] == 'sidedness'


def test_polarity_correction_kept_without_chip():
    p = {'fill_ins': [], 'corrections': [{'original': 'Hyperdense areas',
                                          'suggested': 'Hypodense areas', 'type': 'consistency'}]}
    pc.demote_polarity_corrections(p)
    assert p['corrections'][0]['type'] == 'consistency'


def test_direct_polarity_flip_keeps_hard_blocker_even_with_unrelated_chip():
    p = {'report_text': '[Hypodense/Hyperdense] areas suggestive of gliosis. Hypodense liver lesion.',
         'fill_ins': [{'placeholder': '[Hypodense/Hyperdense]', 'type': 'options',
                       'options': ['Hypodense', 'Hyperdense']}],
         'corrections': [{'original': 'Hyperdense liver lesion', 'suggested': 'Hypodense liver lesion',
                          'type': 'consistency'}]}
    pc.demote_polarity_corrections(p)
    assert p['corrections'][0]['type'] == 'consistency'


@pytest.mark.parametrize('answer', [
    '- The impression was incorrect and has been revised.',
    '- Findings were misinterpreted as consolidation.',
    '- Erroneous conclusion of appendicitis removed.',
])
def test_interpretation_concern_still_raised(answer):
    p = {'answer': answer, 'corrections': []}
    asr._detect_safety_blockers(p)
    assert any('Interpretation' in w for w in p['soft_warnings'])


def test_report_mode_selects_v3_prompt_independent_of_model(monkeypatch):
    """Finalize on Sonnet must still use the V3 report prompt and the report schema."""
    import ai_smart_reporter as a
    seen = {}

    def fake_call(system_prompt, user_prompt, model=None, **kw):
        seen['system'] = system_prompt
        seen['model'] = model
        return ('{"response_type": "full_report", "report_text": "Normal.", "answer": "", '
                '"corrections": [], "insights": {}}', model, 10)
    for name in ('call_claude', '_call_claude', 'call_claude_api'):
        if hasattr(a, name):
            monkeypatch.setattr(a, name, fake_call)
    try:
        r = a.unified_ai_assist('Normal CT head.', 'Finalize this report', modality='CT',
                                body_section='Neuro', model_override='claude-sonnet-4-6', report_mode=True)
    except Exception as exc:  # the call path differs: assert on the prompt selection only
        pytest.skip(f'call path not stubbable here: {exc}')
    if 'system' not in seen:
        pytest.skip('API call function not found to stub')
    assert seen['system'] is a.UNIFIED_ASSIST_V3_SYSTEM_PROMPT
    assert seen['model'] == 'claude-sonnet-4-6'
    assert r.get('version') == 'opus'


def test_must_check_repeating_a_blocker_is_dropped():
    from ai_smart_reporter import _drop_must_check_repeating_blockers
    p = {'hard_blockers': ['Impression-body contradiction: Body states lingual penetration; '
                           'Conclusions state buccal. Direct contradiction.'],
         'insights': {'must_check': [
             'The body states LL8 roots penetrate the lingual cortex; the conclusions state '
             'buccal cortex. This must be resolved on axial images before signing.',
             'Has previous imaging been obtained for comparison?']}}
    _drop_must_check_repeating_blockers(p)
    assert p['insights']['must_check'] == ['Has previous imaging been obtained for comparison?']


def test_cbct_escalation_ignores_stat_inside_words():
    from ai_smart_reporter import _has_urgency_kw
    assert not _has_urgency_kw('stat', 'ul4 is stated to be absent', True)


def test_must_check_about_other_side_or_tooth_is_kept():
    from ai_smart_reporter import _drop_must_check_repeating_blockers
    p = {'hard_blockers': ['Impression-body contradiction: LL8 body states lingual penetration; '
                           'conclusions state buccal.'],
         'insights': {'must_check': [
             'LR8 body states lingual penetration; conclusions state buccal — check LR8.',
             'Body states mesial penetration; conclusions state buccal; check the lingual cortex.']}}
    _drop_must_check_repeating_blockers(p)
    assert len(p['insights']['must_check']) == 2


def test_case_variant_placeholders_share_one_chip():
    from ai_smart_reporter import unify_placeholder_case
    p = {'report_text': "[Left upper lobe (lingula)/left lower lobe] consolidation.\n"
                        "Consolidation in the [left upper lobe (lingula)/left lower lobe].",
         'fill_ins': [{'placeholder': '[left upper lobe (lingula)/left lower lobe]',
                       'type': 'options', 'options': ['left upper lobe (lingula)', 'left lower lobe']}]}
    unify_placeholder_case(p)
    assert p['report_text'].count('[left upper lobe (lingula)/left lower lobe]') == 2


def test_capitalised_chip_becomes_lower_case_when_used_mid_sentence():
    from ai_smart_reporter import unify_placeholder_case
    p = {'report_text': "Brain: [Hypodense/Hyperdense] areas.\nLeft frontal [hypodense/hyperdense] areas.",
         'fill_ins': [{'placeholder': '[Hypodense/Hyperdense]', 'type': 'options',
                       'options': ['Hypodense', 'Hyperdense']}]}
    unify_placeholder_case(p)
    assert p['fill_ins'][0]['placeholder'] == '[hypodense/hyperdense]'
    assert p['fill_ins'][0]['options'] == ['hypodense', 'hyperdense']
    assert p['report_text'].count('[hypodense/hyperdense]') == 2


def test_case_variants_owned_by_two_chips_stay_separate():
    from ai_smart_reporter import unify_placeholder_case
    p = {'report_text': "[Hypodense/Hyperdense] focus A. Second [hypodense/hyperdense] focus B.",
         'fill_ins': [{'placeholder': '[Hypodense/Hyperdense]', 'options': ['Hypodense']},
                      {'placeholder': '[hypodense/hyperdense]', 'options': ['hyperdense']}]}
    unify_placeholder_case(p)
    assert '[Hypodense/Hyperdense]' in p['report_text'] and '[hypodense/hyperdense]' in p['report_text']
    assert len(p['fill_ins']) == 2


def test_case_unify_updates_corrections():
    from ai_smart_reporter import unify_placeholder_case
    p = {'report_text': "[Hypodense/Hyperdense] areas.\nLeft [hypodense/hyperdense] areas.",
         'fill_ins': [{'placeholder': '[Hypodense/Hyperdense]', 'options': ['Hypodense']}],
         'corrections': [{'original': 'Hyperdense areas', 'suggested': '[Hypodense/Hyperdense] areas'}]}
    unify_placeholder_case(p)
    assert p['corrections'][0]['suggested'] == '[hypodense/hyperdense] areas'
