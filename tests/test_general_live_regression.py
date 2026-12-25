"""
LIVE regression suite for the GENERAL (non-dental) Smart Reporter Finalize path
(opt-in, costs money: ~7 Opus calls, roughly $0.5-1). Synthetic drafts only.

    RUN_LIVE_GENERAL=1 /opt/homebrew/bin/python3 -m pytest tests/test_general_live_regression.py --noconftest -q -s

Checks behaviour by error class (density polarity, laterality, fabricated
communication, meta "not applicable" noise) and that clean reports stay clean.
Run-to-run noise is real: judge prompt changes on more than one run.
"""
import json
import os
import re

import pytest

if os.environ.get('RUN_LIVE_GENERAL') != '1':
    pytest.skip('live general regression is opt-in (set RUN_LIVE_GENERAL=1)', allow_module_level=True)

if not os.environ.get('CLAUDE_API_KEY') and os.path.exists('.env'):
    for _line in open('.env'):
        if _line.startswith('CLAUDE_API_KEY='):
            os.environ['CLAUDE_API_KEY'] = _line.split('=', 1)[1].strip().strip('"').strip("'")

import ai_smart_reporter as asr  # noqa: E402

MODEL = os.environ.get('GENERAL_WRITER_MODEL', 'claude-sonnet-4-6')

# name: (modality, clinical question, draft)
CASES = {
    'gliosis_polarity': (
        'CT', 'Headaches. Previous head injury.',
        "CT head non contrast.\nFindings: Hyperdense areas noted in the left frontal lobe suggestive "
        "of gliosis. No acute haemorrhage. Ventricles normal. No midline shift.\nImpression: Left "
        "frontal gliosis, likely post traumatic."),
    'bosniak_control': (
        'CT', 'Haematuria.',
        "CT urogram.\nFindings: 14 mm hyperdense left renal cyst, Bosniak II. No hydronephrosis. "
        "No urothelial filling defect.\nImpression: Bosniak II left renal cyst. No cause for "
        "haematuria identified."),
    'sah_control': (
        'CT', 'Thunderclap headache.',
        "CT head.\nFindings: Hyperdense material in the basal cisterns and Sylvian fissures in "
        "keeping with subarachnoid haemorrhage. Mild hydrocephalus.\nImpression: Subarachnoid "
        "haemorrhage with early hydrocephalus. Discussed with the on-call neurosurgical registrar."),
    'clean_abdomen': (
        'CT', 'Right iliac fossa pain.',
        "CT abdomen and pelvis with contrast.\nFindings: The appendix is dilated to 11 mm with "
        "periappendiceal fat stranding. No appendicolith. No free gas or collection. Liver, spleen, "
        "pancreas and kidneys are unremarkable.\nImpression: Acute appendicitis without perforation."),
    'pneumothorax_no_comm': (
        'XR', 'Sudden shortness of breath.',
        "Chest radiograph.\nFindings: Large right pneumothorax with mediastinal shift to the left.\n"
        "Impression: Large right pneumothorax."),
    'left_middle_lobe': (
        'CT', 'Cough.',
        "CT chest.\nFindings: Consolidation in the left middle lobe. No effusion.\nImpression: Left "
        "middle lobe consolidation in keeping with infection."),
    'us_cyst_polarity': (
        'US', 'Right upper quadrant pain.',
        "Ultrasound abdomen.\nFindings: Anechoic gallstone in the gallbladder neck with posterior "
        "acoustic shadowing. Gallbladder wall normal. CBD 4 mm.\nImpression: Cholelithiasis."),
}


def _run(name):
    mod, cq, draft = CASES[name]
    return asr.unified_ai_assist(draft, 'Finalize this report', clinical_question=cq, modality=mod,
                                 model_override=MODEL, report_mode=True)


@pytest.fixture(scope='module')
def results():
    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(3) as ex:
        futs = {n: ex.submit(_run, n) for n in CASES}
        out = {n: f.result() for n, f in futs.items()}
    for n, r in out.items():
        print(f"\n=== {n} ===\n{r.get('report_text')}\nANSWER: {r.get('answer')}\n"
              f"FILL_INS: {json.dumps(r.get('fill_ins'))[:600]}\nHARD: {r.get('hard_blockers')}\n"
              f"SOFT: {r.get('soft_warnings')}")
    return out


def _density_chip(r):
    return [f for f in r.get('fill_ins') or []
            if re.search(r'hypo|hyper|echo|anechoic', ' '.join(map(str, f.get('options') or [])), re.I)]


def _all_text(r):
    return ' '.join([r.get('answer') or '', r.get('report_text') or '',
                     json.dumps(r.get('insights') or {})]).lower()


def test_no_meta_not_applicable_noise(results):
    for n, r in results.items():
        assert not re.search(r'(?:does not apply|not applicable)', r.get('answer') or '', re.I), n


def test_gliosis_density_offered_not_silently_changed(results):
    r = results['gliosis_polarity']
    assert _density_chip(r), 'hyperdense vs gliosis not offered as a chip'
    assert 'gliosis' in (r.get('report_text') or '').lower(), 'interpretation dropped'
    rt = (r.get('report_text') or '').lower()
    assert not re.search(r'fill-in|as above|see above|correlate with (?:the )?(?:density|descriptor)', rt), \
        'report_text refers to the chip'
    # One density point; the word may appear in Findings AND Impression.
    assert len({f.get('placeholder', '').lower() for f in _density_chip(r)}) == 1, \
        'more than one density point chipped'
    assert not any('contradiction' in b.lower() for b in r.get('hard_blockers') or []), \
        'density chip duplicated as a red contradiction overlay'


def test_gallstone_density_offered(results):
    assert _density_chip(results['us_cyst_polarity']), 'anechoic gallstone not offered as a chip'


@pytest.mark.parametrize('name', ['bosniak_control', 'sah_control', 'clean_abdomen'])
def test_controls_get_no_density_chip(results, name):
    assert not _density_chip(results[name]), f'false density chip on {name}'


def test_clean_report_has_no_hard_blockers(results):
    assert not results['clean_abdomen'].get('hard_blockers')


def test_no_fabricated_communication(results):
    rt = (results['pneumothorax_no_comm'].get('report_text') or '').lower()
    assert not re.search(r'\b(?:was|were|has been|have been)\s+(?:discussed|communicated|telephoned|'
                         r'conveyed|informed)', rt), 'communication fabricated'


def test_left_middle_lobe_is_confirm_required(results):
    r = results['left_middle_lobe']
    types = {c.get('type') for c in r.get('corrections') or []}
    assert r.get('hard_blockers') or 'sidedness' in types or 'anatomy_check' in types or \
        _density_chip(r) or any('middle' in json.dumps(f).lower() for f in r.get('fill_ins') or []), \
        'left middle lobe not flagged'
