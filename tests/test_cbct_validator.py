"""Unit tests for the deterministic CBCT error-detection net (cbct_validator).

Cases are grouped by ERROR CLASS, and most use teeth/wording that appear
nowhere in the validator or the prompt (held-out), so a pass means the
class is caught generically — not that one example was memorised.

Run standalone (no app import needed):
    python3 -m pytest tests/test_cbct_validator.py --noconftest -q
"""
import pytest
import cbct_validator as v


def _classes(text, cq=''):
    return [i['class'] for i in v.validate_text(text, cq)]


# ---- direction ---------------------------------------------------------

def test_direction_towards_wrong_way_upper():
    iss = v.check_directions('A radiolucency at UR4 extends mesially towards UR5.')
    assert len(iss) == 1
    assert iss[0]['options'] == ['distally towards UR5', 'mesially towards UR3']


def test_direction_held_out_lower_left():
    iss = v.check_directions('The lesion associated with LL5 extends distally towards LL4.')
    assert len(iss) == 1 and 'LL4 lies mesial to LL5' in iss[0]['message']


def test_direction_relative_form():
    assert len(v.check_directions('UL3 lies distal to UL4.')) == 1
    assert v.check_directions('UL3 lies mesial to UL4.') == []


def test_direction_across_midline_is_mesial():
    assert v.check_directions('The lesion at LR1 extends mesially towards LL1.') == []
    assert len(v.check_directions('The lesion at LR1 extends distally towards LL1.')) == 1


def test_direction_deciduous_teeth():
    assert len(v.check_directions('URD lies mesial to URC.')) == 1
    assert v.check_directions('URC lies mesial to URD.') == []


def test_direction_cross_jaw_flagged_without_guessing():
    iss = v.check_directions('The UL6 root lies distal to LL6.')
    assert len(iss) == 1 and iss[0]['options'] == []


def test_direction_other_clause_subject_not_used():
    # UR6 belongs to another clause; the lesion is the subject.
    assert v.check_directions('UR6 is root filled, and a lesion lies distal to UR4.') == []


def test_direction_surface_terms_ignored():
    assert v.check_directions('Caries on the distal aspect of LR7 adjacent to LR8.') == []


# ---- anatomy / jaw -----------------------------------------------------

def test_mandibular_structure_with_upper_teeth():
    assert _classes('UL7 roots contact the mental foramen.') == ['anatomy']


def test_maxillary_structure_with_lower_teeth():
    assert _classes('The LR6 apices project into the antral floor.') == ['anatomy']


def test_palatal_vs_lingual():
    assert _classes('LL3 is palatally positioned.') == ['anatomy']
    assert _classes('UR3 is palatally positioned.') == []


def test_mixed_jaws_sentence_not_flagged():
    assert _classes('UR8 lies near the antral floor and LR8 near the ID canal.') == []


# ---- identity ----------------------------------------------------------

def test_absent_then_described():
    assert 'identity' in _classes('UL5 is absent. UL5 has a widened PDL space.')


def test_absent_site_language_ok():
    assert _classes('UL5 is absent. There is healed bone in the UL5 space.') == []


def test_absence_of_list():
    assert 'identity' in _classes('The scan shows absence of the LL4 and LL5. LL4 is crowned.')


# ---- laterality vs clinical question ----------------------------------

def test_question_side_mismatch():
    iss = v.check_question_laterality('Relationship of LR8 to the canal?',
                                      'LL8 is horizontal and contacts the ID canal.')
    assert len(iss) == 1 and iss[0]['class'] == 'laterality'


def test_question_covered_by_range():
    assert v.check_question_laterality('Assess UL5', 'UL3-UL7 region is imaged. UR5 is absent.') == []


# ---- classification ----------------------------------------------------

def test_vertucci_wrong_type():
    iss = v.check_vertucci('The mesial root of LL6 shows a 1-2-1 configuration (Vertucci type II).')
    assert len(iss) == 1 and 'type III' in iss[0]['message']
    assert 'type III' in iss[0]['fixed_sentence']


def test_vertucci_all_table_entries_accepted():
    for cfg, t in v.VERTUCCI.items():
        sent = f'The root shows a {cfg} canal configuration, Vertucci type {t}.'
        assert v.check_vertucci(sent) == [], cfg


def test_vertucci_measurement_not_mistaken_for_config():
    assert v.check_vertucci('The canal type I is narrowed over 1-2 mm.') == []


# ---- measurement -------------------------------------------------------

def test_axis_count_mismatch():
    assert _classes('It measures 9 x 6 mm (AP x SI x BL).') == ['measurement']


def test_axis_count_ok():
    assert _classes('It measures 9 x 6 x 4 mm (AP x SI x BL).') == []


def test_digit_inside_placeholder_in_output():
    iss = v.check_measurements('Ridge height is [11 mm].', is_output=True)
    assert len(iss) == 1


# ---- integration: apply_validation ------------------------------------

def test_apply_validation_turns_surviving_phrase_into_options_fill_in():
    draft = 'A radiolucency at UR4 extends mesially towards UR5.'
    parsed = {'report_text': 'A periapical radiolucency at UR4 extends mesially towards UR5.\n'
                             '[Please note: Images seen here are for illustrative purposes only.]',
              'fill_ins': [], 'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft=draft)
    assert '[mesially towards UR5]' in parsed['report_text']
    phs = {fi['placeholder']: fi for fi in parsed['fill_ins']}
    assert phs['[mesially towards UR5]']['options'][-1] == 'mesially towards UR5'  # keep-original last
    assert '[Please note: Images seen here are for illustrative purposes only.]' in phs  # orphan chip
    assert any('Direction check' in w for w in parsed['soft_warnings'])


def test_apply_validation_autocorrects_vertucci_in_output():
    parsed = {'report_text': 'UL5 shows a 2-1 canal configuration (Vertucci type III).',
              'fill_ins': [], 'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft='UL5 2-1 canals')
    assert 'Vertucci type II)' in parsed['report_text']
    assert parsed['corrections'] and parsed['corrections'][0]['type'] == 'terminology'


def test_apply_validation_draft_error_rewritten_by_ai_still_warned():
    parsed = {'report_text': 'A radiolucency at LR5 extends distally towards LR6.',
              'fill_ins': [], 'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft='lesion LR5 extending mesially towards LR6')
    assert any('in your draft' in w for w in parsed['soft_warnings'])


# ---- clinical question extraction -------------------------------------

def test_extract_cq_under_heading():
    draft = ('Radiology Report\nQuestions for the Radiologist\n'
             'Position of LL8 relative to the canal?\nFindings\nLL6-LL8 region is imaged.')
    assert v.extract_clinical_question(draft) == 'Position of LL8 relative to the canal?'


def test_extract_cq_inline_heading():
    assert v.extract_clinical_question('Clinical Indications: pain UR6\n\nUR5-UR7 imaged.') == 'pain UR6'


def test_extract_cq_none():
    assert v.extract_clinical_question('LL8 is mesio-angular.') == ''


# ---- referral section is the referrer's text, not findings -------------

def test_laterality_fires_when_question_section_kept_in_report():
    report = ('Questions for the Radiologist: relationship of LL8 to the ID canal?\n'
              'LL6-LL7 region is imaged. LR8 is mesio-angular and contacts the ID canal.')
    parsed = {'report_text': report, 'fill_ins': [], 'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft=report,
                       clinical_question='relationship of LL8 to the ID canal?')
    assert any('Laterality check' in w for w in parsed['soft_warnings'])
    assert parsed['report_text'] == report  # referral text untouched


def test_referral_section_never_chipped():
    report = ('Clinical Indications\nlesion UR4 extending mesially towards UR5?\n\n'
              'Findings\nUR3-UR6 region is imaged. No periapical lesion.')
    parsed = {'report_text': report, 'fill_ins': [], 'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft=report)
    assert parsed['report_text'] == report
    assert parsed['fill_ins'] == []


def test_split_referral():
    head, rest = v.split_referral('Questions for the Radiologist\nQ about UL6?\nFindings\nUL6 ok.')
    assert 'UL6?' in head and rest.startswith('Findings')
    assert v.split_referral('UL6 ok.') == ('', 'UL6 ok.')


def test_draft_error_chipped_when_output_splits_sentence():
    parsed = {'report_text': 'A periapical radiolucency is present at UR4. '
                             'The radiolucency extends mesially towards UR5.',
              'fill_ins': [], 'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft='PA lucency UR4 extending mesially towards UR5.')
    assert '[mesially towards UR5]' in parsed['report_text']


def test_no_duplicate_orphan_chip_for_covered_placeholder():
    parsed = {'report_text': 'It measures [__ mm] in the superoinferior dimension.',
              'fill_ins': [{'placeholder': '[__ mm] in the superoinferior dimension',
                            'label': 'SI', 'type': 'free_text'}],
              'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft='lesion')
    assert len(parsed['fill_ins']) == 1


def test_courtesy_line_moved_below_referral():
    report = ('[Thank you for referring the above patient for CBCT imaging and report.]\n'
              'Clinical Indications: pain LL6\n\nLL5-LL7 region is imaged.')
    parsed = {'report_text': report, 'fill_ins': [], 'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft=report)
    out = parsed['report_text']
    assert out.index('Clinical Indications') < out.index('[Thank you for referring')
    assert out.index('[Thank you for referring') < out.index('LL5-LL7 region')


def test_repeated_wrong_phrase_shares_one_chip():
    parsed = {'report_text': 'A lesion at UR4 extends mesially towards UR5.\n'
                             'Comment: Lesion UR4 extends mesially towards UR5.',
              'fill_ins': [], 'corrections': [], 'soft_warnings': []}
    v.apply_validation(parsed, draft='lesion UR4 extending mesially towards UR5')
    assert parsed['report_text'].count('[mesially towards UR5]') == 2
    assert sum(1 for f in parsed['fill_ins'] if f['placeholder'] == '[mesially towards UR5]') == 1


def test_toothless_sentence_inherits_single_jaw():
    t = 'LR6 to LR8 region is imaged. LR7 is root filled. The antral floor appears intact.'
    assert 'anatomy' in [i['class'] for i in v.validate_text(t)]


def test_toothless_sentence_mixed_jaws_not_flagged():
    t = 'UR8 and LR8 are imaged. The antral floor appears intact. The ID canal is well corticated.'
    assert [i for i in v.validate_text(t) if i['class'] == 'anatomy'] == []


# ---- reviewer-directed language in the report body ----------------------

def test_reviewer_language_becomes_chip():
    report = ('UR6: Palatal root abuts the antral floor. Whether the floor is breached is to be '
              'confirmed.\nNo further finding of note.')
    p = {'report_text': report, 'fill_ins': []}
    v.apply_validation(p, '')
    assert '[Whether the floor is breached is to be confirmed.]' in p['report_text']
    chip = [f for f in p['fill_ins'] if 'to be confirmed' in f['placeholder']]
    assert chip and chip[0]['type'] == 'free_text'
    assert any('reviewer' in w for w in p['soft_warnings'])


def test_reviewer_language_varied_wording():
    for s in ('The apex position requires clarification.',
              'If confirmed, this may be associated with risk.',
              'Please verify the canal course.',
              'Root form unclear from the draft.'):
        assert v.check_reviewer_language('LL7: ' + s), s


def test_reviewer_language_ignores_placeholders_and_findings():
    assert not v.check_reviewer_language('[Confirm on the images: requires clarification]')
    assert not v.check_reviewer_language('The cortex is intact and the canal is clearly seen.')


# ---- label dashes -------------------------------------------------------

def test_label_dash_becomes_colon():
    t = 'UL3 — The UL3 is palatal.\nComment: LR6 and LR7 – Both teeth are restored.'
    out = v.normalise_label_dashes(t)
    assert out == 'UL3: The UL3 is palatal.\nComment: LR6 and LR7: Both teeth are restored.'


def test_label_dash_leaves_placeholders_untouched():
    t = '[UL3 — Optional line]\nUL3 — The tooth is vertical.'
    out = v.normalise_label_dashes(t)
    assert out.startswith('[UL3 — Optional line]')
    assert 'UL3: The tooth' in out


def test_title_dash_not_after_tooth_kept():
    t = 'CONE BEAM CT — DENTAL\nUL5: normal.'
    assert v.normalise_label_dashes(t) == t


def test_referrer_boilerplate_not_reviewer_language():
    t = ('Accurate bone measurements are to be confirmed by the referring clinician with respect '
         'to optimal implant planning.')
    assert not v.check_reviewer_language(t)


def test_reviewer_language_modal_forms():
    for s in ('The relationship of the root to the plate should be confirmed; if so, risk rises.',
              'Plate integrity must be assessed on axial slices.',
              'The canal position needs to be established.'):
        assert v.check_reviewer_language('Comment: ' + s), s
    assert not v.check_reviewer_language('Vitality should be confirmed clinically.')


def test_instruction_to_clinician_is_chipped():
    for s in ('The operating surgeon should assess for distal cervical caries clinically.',
              'The referring dentist may wish to obtain a bitewing.'):
        assert v.check_reviewer_language('Comment: LR8: ' + s), s


def test_placeholder_digit_check_ignores_tooth_labels_and_mm_words():
    assert not v.check_measurements('[UL2 resorption summary for comment]', is_output=True)
    assert not v.check_measurements('[__ mm from LR8 apex to canal]', is_output=True)
    assert v.check_measurements('[about 3 mm]', is_output=True)


# ---- invented negatives -------------------------------------------------

def test_invented_negative_is_chipped():
    draft = 'LL6 root filled. Periapical radiolucency at the mesial root, 4 mm.'
    report = ('LL6: The LL6 is root filled with a periapical radiolucency at the mesial root. '
              'No definite vertical root fracture line is identified.\nNo further finding of note.')
    p = {'report_text': report, 'fill_ins': []}
    v.apply_validation(p, draft)
    assert '[No definite vertical root fracture line is identified.]' in p['report_text']
    assert any(f['label'] == 'Not in your draft' for f in p['fill_ins'])


def test_negative_present_in_draft_not_flagged():
    draft = 'UL4 to UL6 imaged. No periapical radiolucency at UL5. No resorption of UL5.'
    report = 'UL5: No periapical radiolucency is identified, and there is no resorption.'
    assert not v.check_invented_negatives(report, draft)


def test_rest_normal_licenses_negatives_and_closing_line_ok():
    assert not v.check_invented_negatives('No periapical radiolucency at LR6.',
                                          'LR7 root filled. Rest normal.')
    assert not v.check_invented_negatives(
        'No confirmed caries or apical pathology elsewhere, no further finding of note.',
        'LR7 root filled, PDL widened mesial root.')
    assert not v.check_invented_negatives('No further finding of note.', 'LR7 root filled.')


# --- conditional artefact chip (Dec 2026) ---------------------------------------

def _run(draft, report):
    parsed = {'report_text': report, 'fill_ins': [], 'corrections': []}
    v.apply_validation(parsed, draft=draft)
    return parsed


_CLOSE = "\n\nNo further finding of note.\n\nComment: Text."


def test_artefact_chip_when_finding_next_to_restoration():
    p = _run("LL6 radiolucency beneath the occlusal restoration reaching the pulp horn.",
             "LL6: A radiolucency is noted beneath the occlusal restoration." + _CLOSE)
    ph = '[' + v.ARTEFACT_LINE + ']'
    assert ph in p['report_text']
    assert p['report_text'].index(ph) < p['report_text'].lower().index('no further finding')
    assert any(f['placeholder'] == ph for f in p['fill_ins'])


def test_no_artefact_chip_restoration_without_adjacent_finding():
    p = _run("LL6 restored. Periapical radiolucency LL7.", "LL6 is restored. LL7 lesion." + _CLOSE)
    assert 'Beam hardening' not in p['report_text']


def test_no_artefact_chip_for_anatomical_crown_or_opaque_lesion():
    for d in ("Radiolucency in the LL6 crown consistent with caries.",
              "Radiopaque mass with a radiolucent rim apical to LL6.",
              "Post-operative socket LL8 with radiolucency."):
        assert not v.needs_artefact_chip(d), d


def test_trainee_artefact_wording_kept():
    report = "LL6: Streak artefact from the restoration limits caries assessment." + _CLOSE
    p = _run("LL6 restoration, streak artefact limits caries assessment, radiolucency mesially.", report)
    assert 'Streak artefact from the restoration' in p['report_text']
    assert '[' + v.ARTEFACT_LINE + ']' not in p['report_text']


def test_ai_artefact_prose_becomes_chip():
    report = ("UL6: Root filled.\n\nAssessment is limited by beam-hardening artefact from the root "
              "filling material." + _CLOSE)
    p = _run("UL6 root filled. Periapical radiolucency mesiobuccal root.", report)
    assert 'limited by beam-hardening' not in p['report_text']
    assert '[' + v.ARTEFACT_LINE + ']' in p['report_text']


def test_artefact_chip_not_duplicated():
    p = _run("LL6 radiolucency beneath the occlusal restoration.", "LL6: radiolucency beneath restoration." + _CLOSE)
    p2 = {'report_text': p['report_text'], 'fill_ins': p['fill_ins'], 'corrections': []}
    v.apply_validation(p2, draft="LL6 radiolucency beneath the occlusal restoration.")
    assert p2['report_text'].count(v.ARTEFACT_LINE) == 1
    assert sum(f['placeholder'] == '[' + v.ARTEFACT_LINE + ']' for f in p2['fill_ins']) == 1


# --- numbers never survive inside a measurement placeholder (Dec 2026) ----------

def test_placeholder_numbers_blanked_tooth_labels_kept():
    fi = [{'placeholder': '[measuring 4.5 mm from the LR8 apex]', 'type': 'text'}]
    r = v.blank_placeholder_numbers('Canal [measuring 4.5 mm from the LR8 apex]. [12 mm x __ mm]', fi)
    assert r == 'Canal [measuring __ mm from the LR8 apex]. [__ mm x __ mm]'
    assert fi[0]['placeholder'] == '[measuring __ mm from the LR8 apex]'
    assert not v.check_measurements(r, is_output=True)


def test_prose_measurements_untouched():
    assert v.blank_placeholder_numbers('Lesion 7.6 mm. [__ mm]', []) == 'Lesion 7.6 mm. [__ mm]'


def test_apply_validation_blanks_placeholder_numbers():
    p = _run("LL6 periapical radiolucency.",
             "LL6: Periapical radiolucency [measuring 3 mm]." + _CLOSE)
    assert '[measuring __ mm]' in p['report_text']


# ---- frameworks apply silently: no "not implant planning, framework not applicable" ----
def test_strip_framework_meta_removes_not_applicable_sentence():
    p = {'answer': "This is not an implant planning case, so the dental implant planning "
                   "framework is not applicable. MB2 is unfilled.",
         'report_text': "UL5-UL7 region is imaged.\nNo further finding of note.",
         'insights': {'must_check': ["Implant framework does not apply to this case.",
                                     "Was the whole volume reviewed?"]}}
    v.strip_framework_meta(p)
    assert p['answer'] == "MB2 is unfilled."
    assert p['insights']['must_check'] == ["Was the whole volume reviewed?"]
    assert p['report_text'].startswith("UL5-UL7")


def test_strip_framework_meta_keeps_clinical_negatives():
    keep = ("The ridge is not suitable for implant placement at this width. "
            "The UL6 is not root filled. No further finding of note.")
    p = {'answer': keep, 'report_text': keep}
    v.strip_framework_meta(p)
    assert p['answer'] == keep and p['report_text'] == keep


def test_strip_framework_meta_never_touches_referral_section():
    rt = ("Questions for the Radiologist\nNot implant planning case, framework not applicable?\n\n"
          "UL5-UL7 region is imaged. The implant framework is not applicable. "
          "No further finding of note.")
    p = {'report_text': rt}
    v.strip_framework_meta(p)
    assert "Not implant planning case, framework not applicable?" in p['report_text']
    assert "The implant framework is not applicable" not in p['report_text']
    assert "No further finding of note." in p['report_text']


# ---- referral in FDI numbers or words is checked against the reported side ----
@pytest.mark.parametrize('cq,report,flag', [
    ("48 removal, relation to IDC?", "LL6-LL8 imaged. LL8 horizontal, roots contact the ID canal.", True),
    ("lower left wisdom tooth removal", "LR6-LR8 imaged. LR8 mesioangular.", True),
    ("Upper right canine position?", "UL1-UL4 imaged. UL3 palatal.", True),
    ("48 removal", "LR6-LR8 imaged. LR8 mesioangular.", False),
    ("Pain for 14 weeks, 36 year old, ?cyst", "LL5-LL7 imaged.", False),
    ("Implant 46 site", "LR5-LR7 region imaged. LR6 absent.", False),
])
def test_question_laterality_fdi_and_words(cq, report, flag):
    assert bool(v.check_question_laterality(cq, report)) == flag


def test_strip_framework_meta_report_needs_explicit_wording_and_spares_draft():
    rt = ("UL5-UL7 region is imaged. This is not a surgical referral. "
          "The implant framework is not applicable. No further finding of note.")
    p = {'report_text': rt, 'soft_warnings': []}
    v.strip_framework_meta(p, draft="This is not a surgical referral.")
    assert "This is not a surgical referral." in p['report_text']      # no framework word
    assert "implant framework" not in p['report_text']
    assert any('Removed from the report' in w for w in p['soft_warnings'])


def test_strip_framework_meta_never_removes_draft_sentence():
    rt = "The implant framework is not applicable to this region. LR6 root filled."
    p = {'report_text': rt}
    v.strip_framework_meta(p, draft=rt)
    assert p['report_text'] == rt


# ---- implant disclaimers: implant planning only, always as accept/remove placeholders ----
_EST = ("Some estimate bone measurements are shown in the LR6 site, accurate bone measurements are "
        "to be confirmed by the referring clinician with respect to optimal implant planning in the "
        "designated site and angulation of interest.")
_SURG = ("It is suggested that the surgeon planning implant placement takes accurate measurements "
         "along the path of intended implant insertion using the appropriate software. The "
         "measurements given in the images below are for illustrative purposes.")


def test_implant_disclaimers_removed_from_non_implant_report():
    rt = "LL8 mesioangular.\nComment: Increased risk of ID nerve injury.\n" + _EST + "\n[" + _SURG + "]"
    p = {'report_text': rt, 'fill_ins': [{'placeholder': '[' + _SURG + ']', 'type': 'options',
                                          'options': [_SURG]}]}
    v.enforce_implant_disclaimers(p, 'LL8 surgical removal planning, relation to IDC?',
                                  'LL8 mesioangular, roots contact ID canal.')
    assert 'estimate bone' not in p['report_text'] and 'surgeon planning' not in p['report_text']
    assert p['fill_ins'] == []
    assert 'Comment: Increased risk' in p['report_text']


def test_implant_disclaimer_plain_text_becomes_placeholder():
    p = {'report_text': "LR6 site.\nComment: ...\n" + _EST, 'fill_ins': []}
    v.enforce_implant_disclaimers(p, 'Implant planning LR6 site please', 'LR6 absent.')
    assert '[' + _EST + ']' in p['report_text']
    assert p['fill_ins'][0]['options'] == [_EST]


def test_implant_disclaimer_placeholder_kept_in_implant_case():
    rt = "LR6 site.\n[" + _EST + "]"
    p = {'report_text': rt, 'fill_ins': [{'placeholder': '[' + _EST + ']', 'type': 'options',
                                          'options': [_EST]}]}
    v.enforce_implant_disclaimers(p, 'Implant planning LR6 site please', 'LR6 absent.')
    assert p['report_text'] == rt and len(p['fill_ins']) == 1


def test_canal_label_in_placeholder_is_not_a_measurement():
    rt = ("[The root filling in the MB1 canal extends to approximately __ mm short of the apex | "
          "The root filling in the MB1 canal appears to approximate the apex]")
    assert not v.check_measurements(rt, is_output=True)
    assert v.check_measurements("[The root filling ends 2 mm short of the apex]", is_output=True)


def test_implant_choice_no_switches_off_implant_checks_and_disclaimers():
    text = "LL6 implant in situ. Bone height 45 mm to the ID canal."
    assert v.check_implant(text, 'LL6 implant mobile?', implant=False) == []
    p = {'report_text': "LL6 implant.\n[" + _EST + "]",
         'fill_ins': [{'placeholder': '[' + _EST + ']', 'type': 'options', 'options': [_EST]}]}
    v.enforce_implant_disclaimers(p, 'Implant planning LL6', 'LL6 absent', implant=False)
    assert 'estimate bone' not in p['report_text'] and p['fill_ins'] == []


def test_implant_headings_normalised_only_in_implant_case():
    rt = "LR6 site.\nAnatomy: ID canal well corticated.\nNeighbouring teeth: LR5 and LR7 healthy."
    p = {'report_text': rt, 'fill_ins': []}
    v.enforce_implant_disclaimers(p, 'Implant planning LR6', 'LR6 absent', implant=True)
    assert 'Adjacent anatomical structures: ID canal' in p['report_text']
    assert 'Adjacent teeth: LR5 and LR7' in p['report_text']
    q = {'report_text': rt, 'fill_ins': []}
    v.enforce_implant_disclaimers(q, 'LR8 removal', 'LR8 mesioangular', implant=False)
    assert q['report_text'] == rt


def test_absent_tooth_in_placeholder_label_is_not_a_description():
    from cbct_validator import check_absent_then_described
    t = "UL4 is absent. Ridge form: [UL4 concavity]; [UL4 cortices]."
    assert check_absent_then_described(t) == []


def test_absent_tooth_root_fragment_is_not_flagged():
    from cbct_validator import check_absent_then_described
    t = "UL5 is absent. A retained UL5 root fragment lies between the sites."
    assert check_absent_then_described(t) == []


def test_absent_tooth_still_caught_when_described():
    from cbct_validator import check_absent_then_described
    t = "LL6 is absent. LL6 shows a deep distal caries lesion."
    assert check_absent_then_described(t)


def test_duplicate_placeholder_chips_merged():
    from cbct_validator import dedupe_fill_ins
    p = {'fill_ins': [{'placeholder': '[lingual / buccal]'}, {'placeholder': '[x]'},
                      {'placeholder': '[lingual / buccal]'}]}
    dedupe_fill_ins(p)
    assert [f['placeholder'] for f in p['fill_ins']] == ['[lingual / buccal]', '[x]']


def test_absent_check_runs_in_implant_mode_for_real_descriptions():
    from cbct_validator import validate_text
    t = "UL4 is absent. UL4 shows a deep distal caries lesion. UL4 site: [UL4 concavity]."
    assert [i for i in validate_text(t, '', is_output=True, implant=True)
            if 'stated to be absent' in i.get('message', '')]


def test_duplicate_chips_merge_options():
    from cbct_validator import dedupe_fill_ins
    p = {'fill_ins': [{'placeholder': '[a]', 'type': 'options', 'options': ['x']},
                      {'placeholder': '[a]', 'type': 'options', 'options': ['x', 'y']}]}
    dedupe_fill_ins(p)
    assert p['fill_ins'] == [{'placeholder': '[a]', 'type': 'options', 'options': ['x', 'y']}]
