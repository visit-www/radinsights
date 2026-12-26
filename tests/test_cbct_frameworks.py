"""Tests for per-case framework selection (cbct_frameworks).
Run: python3 -m pytest tests/test_cbct_frameworks.py --noconftest -q
"""
import pytest
from cbct_frameworks import select_frameworks, framework_section, FRAMEWORKS


def test_third_molar_removal_gets_surgical():
    k = select_frameworks('LL8 position for surgical removal, relation to IDC?', 'LL8 mesioangular')
    assert 'third_molar' in k and 'surgical' in k


def test_impacted_canine():
    k = select_frameworks('Position of upper canines? resorption of incisors?', 'UR3 unerupted, palatal')
    assert 'canine' in k and 'surgical' in k


def test_supernumerary():
    assert 'supernumerary' in select_frameworks('?mesiodens for removal', '')


def test_endo_question_not_surgical():
    k = select_frameworks('?missed canal LL6 persistent pain post RCT', 'LL6 root filled')
    assert k == ['endodontic']
    assert 'Leave review.surgeon_checklist empty' in framework_section(
        '?missed canal LL6 persistent pain post RCT', 'LL6 root filled')


def test_implant_case():
    assert select_frameworks('Pre implant assessment LL4 site', '')[0] == 'implant'


def test_lesion_case():
    assert 'lesion' in select_frameworks('dense bony island below LR6, monitor?', '')


def test_routine_draft_words_do_not_add_frameworks_when_question_given():
    # 'apical' and 'antral' in a normal sentence must not pull in endo/sinus frameworks
    k = select_frameworks('Pre implant analysis LL4', 'No apical pathology. Antral floor intact.')
    assert k == ['implant']


def test_no_question_draft_drives_selection():
    assert 'endodontic' in select_frameworks('', 'UL6 root filled, periapical radiolucency')


def test_unknown_case_has_none_note():
    assert 'FRAMEWORK FOR THIS CASE: none' in framework_section('please report', 'scan reviewed')


def test_max_four():
    k = select_frameworks('implant, extraction of UR8, sinus, cyst, endo retreat, canine, mesiodens', '')
    assert len(k) <= 4


def test_frameworks_have_no_worked_tooth_examples():
    import re
    for name, text in FRAMEWORKS.items():
        assert not re.search(r'\b(UR|UL|LR|LL)\s?[1-8A-E]\b', text), name


def test_implant_planning_mode_puts_blanks_in_report():
    from cbct_frameworks import implant_planning_mode
    cq, draft = 'Implant LR5 site, is there good depth and space?', 'LR5 absent, healed site.'
    assert implant_planning_mode(cq, draft)
    fs = framework_section(cq, draft)
    assert 'COMPLETION MODE' in fs and 'do NOT add placeholders' not in fs
    assert 'SHOWN ON THE IMAGES' not in fs


def test_implant_mode_without_referral_question():
    from cbct_frameworks import implant_planning_mode
    assert implant_planning_mode('', 'Pre-implant assessment. LL6 absent, healed ridge.')


def test_socket_word_alone_is_not_implant_mode():
    from cbct_frameworks import implant_planning_mode
    cq, draft = 'LR8 removal, relation to IDC?', 'LR8 mesioangular. Healing socket of LR7.'
    assert not implant_planning_mode(cq, draft)
    fs = framework_section(cq, draft)
    assert 'COMPLETION MODE' not in fs and 'do NOT add placeholders' in fs


def test_endo_framework_unchanged_by_implant_mode():
    fs = framework_section('?missed canal LL6 persistent pain post RCT', 'LL6 root filled')
    assert 'COMPLETION MODE' not in fs
    assert 'when there is NO referral question, add NO placeholders' in fs


def test_implant_with_other_framework_keeps_questions_for_others():
    fs = framework_section('Implant UR6 site, also UR8 extraction', 'UR6 absent. UR8 unerupted.')
    assert 'COMPLETION MODE' in fs and 'for the OTHER frameworks' in fs


def test_implant_mode_detected_from_draft_without_the_word_implant():
    from cbct_frameworks import implant_planning_mode
    draft = ("LR3-LR6 region imaged. LR5 absent. The edentulous LR5 site shows good bone infill. "
             "Buccolingual width at the crest 6.4 mm. Vertical bone height above the ID canal 10.3 mm.")
    assert implant_planning_mode('', draft)
    assert implant_planning_mode('', "UL6 is missing. Bone height to the antral floor 6 mm, buccopalatal width 7 mm.")


def test_implant_mode_off_for_impacted_tooth_with_absent_neighbour():
    from cbct_frameworks import implant_planning_mode
    assert not implant_planning_mode('', "UR3 unerupted palatal. UR4 absent. Bone height adequate, buccolingual width noted.")
    assert not implant_planning_mode('', "LR8 mesioangular, roots contact the ID canal. Healed LR7 socket noted.")


def test_implant_block_not_sent_for_non_implant_case():
    # 'healed socket' in an endo case used to pull in the whole IMPLANT block,
    # and the model then wrote "this is not implant planning ... not applicable".
    s = framework_section('UL6 pain after RCT, missed MB2?',
                          'UL5-UL7 imaged. Healed socket UL5 region. UL6 root filled')
    assert 'IMPLANT' not in s
    assert 'ENDODONTIC' in s.upper()


def test_implant_block_kept_when_referral_asks_about_ridge():
    assert 'IMPLANT PLANNING' in framework_section('Ridge augmentation assessment UL6 site', '')
    assert 'COMPLETION MODE' in framework_section('Implant planning UL6 please', 'UL6 absent')


# ---- implant planning is the trainee's choice (button), checked against the draft ----
from cbct_frameworks import implant_planning_check, implant_framework_applies  # noqa: E402

_EXISTING = ("LL6 implant in situ with peri-implant radiolucency and loss of crestal bone. "
             "Bone height to ID canal 4 mm.")


def test_yes_on_existing_implant_complication_is_refused_with_notice():
    ok, notice = implant_planning_check('LL6 implant painful, mobile?', _EXISTING)
    assert not ok and 'existing implant' in notice and 'NOT applied' in notice


def test_yes_on_non_planning_draft_is_refused_with_notice():
    ok, notice = implant_planning_check('UL6 pain after RCT', 'UL6 root filled. MB2 unfilled.')
    assert not ok and 'NOT applied' in notice


@pytest.mark.parametrize('cq,draft', [
    ('Implant planning LR6 please', 'LR6 absent. Healed ridge.'),
    ('Failed implant LR6, plan replacement implant?', 'LR6 implant fractured. Bone height 9 mm.'),
    ('', 'LR5 and LR6 are absent. Bone height 11 mm, width 6 mm.'),
])
def test_yes_on_planning_draft_is_accepted(cq, draft):
    assert implant_planning_check(cq, draft) == (True, '')


def test_choice_forces_framework_in_or_out():
    # "No" wins even when the text says implant planning
    assert 'IMPLANT' not in framework_section('Implant planning LR6', 'LR6 absent', implant=False)
    assert not implant_framework_applies('Implant planning LR6', 'LR6 absent', implant=False)
    # "Yes" (checked) switches completion mode on even without the word 'implant'
    s = framework_section('', 'LR6 site. Bone height 10 mm.', implant=True)
    assert 'COMPLETION MODE' in s
    # an existing-implant complication case never gets the block when the answer is No
    assert 'IMPLANT PLANNING' not in framework_section('LL6 implant mobile?', _EXISTING, implant=False)


# ---- Genioplasty planning (report-type bar) ----
from cbct_frameworks import genioplasty_check, framework_section as _fs


def test_genioplasty_check_accepts_planning_wording():
    assert genioplasty_check('', 'Planned Le Fort I and genioplasty. Chin deviated to the left.')[0]
    assert genioplasty_check('Orthognathic work-up, skeletal class III', '')[0]


def test_genioplasty_check_refuses_unrelated_draft():
    ok, notice = genioplasty_check('LL8 removal', 'LL8 mesioangular, close to the ID canal.')
    assert not ok and 'NOT applied' in notice


def test_genioplasty_mode_sends_only_its_template():
    out = _fs('Planned genioplasty', 'LL8 impacted. Remove LL8. Implant planning LR6 site.',
              report_type='genioplasty')
    assert 'GENIOPLASTY / ORTHOGNATHIC PRE-SURGICAL PLANNING' in out
    for other in ("SURGEON'S CHECKLIST", 'THIRD MOLAR:', 'IMPLANT PLANNING —', 'ORTHOGNATHIC / DENTOFACIAL'):
        assert other not in out
    assert 'NEVER write SNA, SNB, ANB, Wits' in out


def test_report_type_none_keeps_old_output():
    d = 'Implant planning LR6 site. Bone height 12 mm.'
    assert _fs('', d, implant=True) == _fs('', d, implant=True, report_type=None)


def test_genioplasty_check_refuses_pell_gregory_class():
    ok, _ = genioplasty_check('LL8 removal', 'LL8 mesioangular, Pell and Gregory Class II, position B.')
    assert not ok
    assert not genioplasty_check('', 'Lesion in the symphysis region. Kennedy class III.')[0]


def test_genioplasty_check_accepts_skeletal_class():
    assert genioplasty_check('', 'Class II skeletal pattern, retrognathic mandible.')[0]
    assert genioplasty_check('', 'Skeletal class III for bimaxillary surgery.')[0]
