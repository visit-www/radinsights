"""Unit tests for the implant-planning checks in cbct_validator (no API calls).

    python3 -m pytest tests/test_cbct_implant_checks.py --noconftest -q
"""
import cbct_validator as v

CQ = 'Implant planning LR5'

REAL = ("LR5 site: The mesiodistal extent of bone available between the LR6 and LR4, measured at the "
        "level of the mid-roots, is approximately 12.3 mm. The ridge is healed. The maximum bone "
        "resorption reaches up to 3.8 mm in height just distal to the LR6 at the alveolar crest. "
        "Centrally, the vertical bone available from the superior margin of the inferior dental canal "
        "is 10.3 mm. The buccolingual dimension at the crest ranges from approximately 6.4 mm in the "
        "mesial aspect, 8.7 mm in the mid-portion and approximately 10.2 mm in the distal aspect. The "
        "buccal cortical plate measures approximately 1.9 mm and the lingual cortical plate thickness "
        "is 2.4 mm at the crest. The mental foramen is 2.8 mm distal to the distal lamina dura of the "
        "LR4 and 7.1 mm mesial to the mesial lamina dura of the LR6.")


def _by(issues, cls):
    return [i for i in issues if i['class'] == cls]


# ---- the real motivating case -------------------------------------------

def test_real_case_flags_only_the_direction():
    iss = v.validate_text(REAL, CQ)
    d = _by(iss, 'direction')
    assert len(d) == 1 and d[0]['span'] == 'distal to the LR6'
    assert d[0]['options'] == ['mesial to the LR6']
    assert _by(iss, 'consistency') == []          # every value is plausible
    adv = [i for i in iss if i.get('advisory')]
    assert len(adv) == 1 and 'within the LR5 site' in adv[0]['message']


def test_real_case_detected_without_clinical_question():
    # 'mesiodistal extent of bone' / 'bone available' mark an implant case
    assert any(i['class'] == 'direction' for i in v.validate_text(REAL))


def test_real_case_apply_validation_chip_and_must_check():
    p = {'report_text': REAL, 'fill_ins': [], 'insights': {'must_check': ['Existing item']}}
    v.apply_validation(p, draft=REAL, clinical_question=CQ)
    assert '[distal to the LR6]' in p['report_text']
    chip = next(f for f in p['fill_ins'] if f['placeholder'] == '[distal to the LR6]')
    assert chip['options'] == ['mesial to the LR6', 'distal to the LR6']
    mc = p['insights']['must_check']
    assert mc[0] == 'Existing item' and any('mesiodistal span' in m for m in mc)
    assert p['validator_advisories']
    # advisories never enter the report text
    assert 'mesiodistal span' not in p['report_text']


# ---- 7a site-facing direction -------------------------------------------

def test_facing_surfaces_are_not_flagged():
    t = ("LR5 site: bone loss of 2 mm on the distal aspect of LR4 and 3 mm just mesial to the LR6. "
         "The mesiodistal space is 7.5 mm.")
    assert _by(v.check_implant(t, CQ), 'direction') == []


def test_mesial_neighbour_wrong_surface():
    t = "LR5 site: crestal bone loss of 2 mm on the mesial aspect of LR4. The mesiodistal space is 7.5 mm."
    d = _by(v.check_implant(t, CQ), 'direction')
    assert len(d) == 1 and d[0]['options'] == ['distal aspect of LR4']


def test_tooth_after_surface_form_upper():
    t = "Edentulous UL4 region: a 2 mm crestal defect at the UL5 distal aspect. Implant planned."
    d = _by(v.check_implant(t, 'implant UL4'), 'direction')
    assert len(d) == 1 and d[0]['options'] == ['UL5 mesial aspect']


def test_midline_site_faces_mesial_of_contralateral_central():
    ok = "UR1 site: bone loss of 2 mm at the mesial aspect of UL1. Implant planned."
    bad = "UR1 site: bone loss of 2 mm at the distal aspect of UL1. Implant planned."
    assert _by(v.check_implant(ok, 'implant'), 'direction') == []
    assert len(_by(v.check_implant(bad, 'implant'), 'direction')) == 1


def test_neighbour_own_pathology_not_flagged():
    t = "LR5 site: implant planned. There is caries on the distal aspect of LR6."
    assert _by(v.check_implant(t, CQ), 'direction') == []


def test_neighbour_as_subject_not_flagged():
    t = "LR5 site: implant planned. The LR6 shows bone loss on the distal aspect of LR6."
    assert _by(v.check_implant(t, CQ), 'direction') == []


def test_finding_outside_the_site_paragraph_not_flagged():
    t = "LR5 site: implant planned, 7 mm mesiodistal space.\n\nLR7: bone loss at the mesial aspect of LR6."
    assert _by(v.check_implant(t, CQ), 'direction') == []


def test_two_sites_either_side_skip():
    t = "LR5 and LR7 sites: LR5 site and LR7 site. Bone loss on the distal aspect of LR6. Implants planned."
    assert _by(v.check_implant(t, 'implant'), 'direction') == []


# ---- 7b measurement plausibility ----------------------------------------

def test_decimal_slip_vertical_height():
    t = "LR5 site: the vertical bone available above the inferior dental canal is 103 mm."
    c = _by(v.check_implant(t, CQ), 'consistency')
    assert len(c) == 1 and 'decimal point slip' in c[0]['message']
    assert c[0]['options'] == ['103 mm', '__ mm']


def test_md_out_of_range_and_multi_site_scaling():
    one = "LR5 site: the mesiodistal space is 22 mm."
    two = "LR5 and LR6 sites (LR5 site, LR6 site): the mesiodistal space is 22 mm."
    assert len(_by(v.check_implant(one, CQ), 'consistency')) == 1
    assert _by(v.check_implant(two, CQ), 'consistency') == []


def test_cortical_and_bl_ranges():
    t = ("LR5 site: the buccal cortical plate measures 7 mm. The buccolingual width at the crest is "
         "0.8 mm.")
    kinds = sorted(i['kind'] for i in _by(v.check_implant(t, CQ), 'consistency'))
    assert kinds == ['bl', 'cortical']


def test_implant_simulation_range():
    ok = "LR5 site: a 4.1 x 10 mm implant is simulated."
    bad = "LR5 site: a 4.1 x 25 mm implant is simulated."
    assert _by(v.check_implant(ok, CQ), 'consistency') == []
    c = _by(v.check_implant(bad, CQ), 'consistency')
    assert len(c) == 1 and c[0]['options'] == ['4.1 x 25 mm', '__ x __ mm']


def test_plausibility_chip_is_digit_free_and_keeps_value():
    t = "LR5 site: the vertical bone available above the inferior dental canal is 103 mm."
    p = {'report_text': t, 'fill_ins': []}
    v.apply_validation(p, draft=t, clinical_question=CQ)
    chip = next(f for f in p['fill_ins'] if f['label'] == 'Check measurement')
    assert chip['options'] == ['103 mm', '__ mm']
    ph = chip['placeholder']
    assert ph in p['report_text'] and not any(ch.isdigit() for ch in ph)
    assert '103 mm' not in p['report_text']
    # a second pass (e.g. repair) does not re-chip or blank anything
    again = {'report_text': p['report_text'], 'fill_ins': list(p['fill_ins'])}
    v.apply_validation(again, draft=t, clinical_question=CQ)
    assert again['report_text'] == p['report_text']


# ---- 7c arithmetic -------------------------------------------------------

def test_foramen_sum_exceeds_md():
    t = ("LR5 site: the mesiodistal space is 7.0 mm. The mental foramen is 4.2 mm distal to the LR4 "
         "and 5.1 mm mesial to the LR6.")
    iss = v.check_implant(t, CQ)
    c = [i for i in _by(iss, 'consistency') if 'Arithmetic' in i['message']]
    assert len(c) == 1 and '9.3 mm' in c[0]['message']
    assert not any('within' in i['message'] for i in iss if i.get('advisory'))


def test_foramen_outside_site_no_within_advisory():
    t = ("LR5 site: the mesiodistal space is 9 mm. The mental foramen is 2 mm mesial to the LR4 "
         "and 3 mm mesial to the LR6.")
    assert not any('within' in i['message'] for i in v.check_implant(t, CQ) if i.get('advisory'))


def test_narrow_ridge_for_diameter_advisory():
    t = ("LR5 site: the buccolingual width at the crest is 6.0 mm. A 4.1 x 10 mm implant is "
         "simulated. The vertical bone available above the inferior dental canal is 14 mm.")
    adv = [i['message'] for i in v.check_implant(t, CQ) if i.get('advisory')]
    assert len(adv) == 1 and 'Ridge width' in adv[0]


def test_wide_ridge_no_advisory():
    t = ("LR5 site: the buccolingual width at the crest is 8.0 mm. A 4.1 x 10 mm implant is "
         "simulated. The vertical bone available above the inferior dental canal is 14 mm.")
    assert [i for i in v.check_implant(t, CQ) if i.get('advisory')] == []


def test_length_vs_canal_margin_advisory():
    t = ("LR5 site: the vertical bone available above the inferior dental canal is 10.3 mm. "
         "A 4.1 x 10 mm implant is simulated. The buccolingual width at the crest is 8 mm.")
    adv = [i['message'] for i in v.check_implant(t, CQ) if i.get('advisory')]
    assert len(adv) == 1 and 'Safety margin' in adv[0]


def test_simulation_in_separate_paragraph_still_used():
    t = ("LR5 site: the buccolingual width at the crest is 5.5 mm.\n\n"
         "Implant simulation: 4.0 x 8 mm.")
    assert any('Ridge width' in i['message'] for i in v.check_implant(t, CQ) if i.get('advisory'))


# ---- non-implant reports stay silent -------------------------------------

def test_non_implant_report_no_flags():
    t = ("LR6: The LR6 is root filled. There is a 4 mm periapical radiolucency at the distal root. "
         "Widened PDL space distal to the LR6. The lesion measures 103 mm.")
    assert v.check_implant(t, 'Root canal retreatment LR6') == []


def test_extraction_socket_report_not_implant_without_signal():
    t = "LR8 socket: the socket is healing; bone loss of 3 mm at the mesial aspect of LR7."
    assert v.check_implant(t, 'Post-extraction review LR8') == []


def test_site_facing_caught_in_separate_headed_paragraph():
    """Live run: the model split the site into headed paragraphs; the neighbour
    paragraph never repeats 'LR5', but in a single-site report it is still the site."""
    import cbct_validator as v
    text = ("The LR3 to LR7 region is imaged. LR5 is absent.\n\n"
            "LR5 implant site: The LR5 site has healed with good bone infill.\n\n"
            "Neighbouring teeth: LR4 and LR6 show no periapical pathology. There is vertical bone "
            "loss on the distal surface of LR6, extending approximately 4 mm from the CEJ.\n")
    issues = v.check_site_facing(text)
    assert any('mesial surface of LR6' in (i.get('options') or [''])[0] for i in issues)


def test_letter_suffix_is_unbounded_and_digit_free():
    import cbct_validator as v
    seen = {v._letter_suffix(n) for n in range(1, 500)}
    assert len(seen) == 499 and not any(ch.isdigit() for s in seen for ch in s)
    assert v._letter_suffix(1) == 'b'


def test_option_blanks_are_stripped_so_one_click_inserts_a_complete_phrase():
    import cbct_validator as v
    f = [{'options': ['An anterior loop of the ID canal is present, measuring __ mm in length.',
                      'No anterior loop of the ID canal is identified.']},
         {'options': ['Interarch space can be assessed and measures __ mm.', 'not measured']}]
    v.clean_option_blanks(f)
    assert f[0]['options'][0] == 'An anterior loop of the ID canal is present.'
    assert f[1]['options'][0] == 'Interarch space can be assessed.'
    assert not any('__' in o for fi in f for o in fi['options'])


def test_no_plausibility_flags_for_two_site_span_or_lesion_dimensions():
    """Live run: a 20 mm span across LR5+LR6 and a 3.3 mm lesion dimension were flagged."""
    import cbct_validator as v
    text = ("LR5 and LR6 implant planning sites: LR5 and LR6 are absent with healed extraction "
            "sockets.\n\nSpace: The mesiodistal space across the LR5 and LR6 span measures 20 mm "
            "at the alveolar crest and 16.9 mm at the height of contour.\n\n"
            "Midline lesion: a buccal radiopaque mass measuring 3.3 mm mesiodistal x 3.1 mm "
            "buccolingual x 5.3 mm superoinferior.\n")
    assert v.check_implant_plausibility(text) == []


def test_level_values_are_positions_not_measurements():
    import cbct_validator as v
    text = ("LR5 implant site: the buccal cortical plate is absent at the crest and measures 2.1 mm "
            "at 9.7 mm below the crest. The lingual cortical plate measures 0.6 mm at the crest.")
    assert v.check_implant_plausibility(text) == []


def test_decimal_comma_and_double_point_become_notation_chips():
    import cbct_validator as v
    issues = v.check_decimal_notation("The lingual cortical plate increases to 2,6 mm. A lesion of 10.3 x 5..4 mm.")
    assert [i['options'][0] for i in issues] == ['2.6 mm', '5.4 mm']
    assert v.check_decimal_notation("Widths of 7.1 mm, 6.8 mm and 7.9 mm.") == []


def test_dropped_trainee_measurements_are_surfaced():
    import cbct_validator as v
    draft = "Mental foramen 18 mm reseal to LR7. Lesion 10.3 X 5..4 mm. Width 4.3 mm and 7.1 mm."
    report = "The mental foramen lies [mental foramen to LR7]. Lesion 10.3 x [dim] mm. Width 4.3 mm and 7.1 mm."
    fill_ins = [{'placeholder': '[dim]', 'options': ['not measured']}]
    assert [x[0] for x in v.dropped_measurements(draft, report, fill_ins)] == ['18', '5..4']
    fill_ins[0]['options'] = ['5.4 mm', 'not measured']   # kept as an option -> not dropped
    assert [x[0] for x in v.dropped_measurements(draft, report, fill_ins)] == ['18']


def test_stated_healing_fills_its_chip():
    import cbct_validator as v
    fi = [{'placeholder': '[UL6 site healing]', 'label': 'UL6 · healing',
           'options': ['healed with bone infill', 'residual socket outline visible', 'graft material present']}]
    rep, keep = v.apply_stated_healing("Site: UL6 site [UL6 site healing].", list(fi), "UL6 site healed.")
    assert rep == "Site: UL6 site healed with bone infill." and keep == []
    # Draft states two states (healed AND residual outline): leave the choice to the trainee.
    rep, keep = v.apply_stated_healing("Site: [UL6 site healing].", list(fi),
                                       "Healed sockets. Residual socket outlines are identified.")
    assert keep and '[UL6 site healing]' in rep


def test_correct_facing_surface_chip_is_undone_and_silent_fix_is_shown():
    import cbct_validator as v
    draft = ("LR5 implant site. LR5 absent. The mental foramen lies 2.1 mm from the distal lamina dura "
             "of the LR4. There is vertical bone loss distal to the LR6.")
    report = ("The mental foramen lies 2.1 mm from the [LR4 lamina dura surface] of the LR4. "
              "Vertical bone loss on the mesial surface of the LR6.")
    fi = [{'placeholder': '[LR4 lamina dura surface]', 'options': ['mesial lamina dura', 'distal lamina dura']}]
    rep, keep = v.restore_correct_facing(report, list(fi), draft)
    assert 'distal lamina dura of the LR4' in rep and keep == []
    corr = v.surface_silent_facing_fixes(rep, [], draft)
    assert corr and corr[0]['original'] == 'distal to the LR6'


def test_trainee_values_return_as_first_chip_option():
    import cbct_validator as v
    report = "A [dim a] x [dim b] mm lesion. Foramen [to LR7] mesial to LR7."
    fill_ins = [{'placeholder': p, 'type': 'options', 'options': ['not measured']}
                for p in ('[dim a]', '[dim b]', '[to LR7]')]
    corr = [{'original': '10.3 X 5..4 mm', 'suggested': '[dim a] x [dim b] mm'},
            {'original': '18 mm reseal to LR7', 'suggested': '[to LR7] mesial to LR7'}]
    v.restore_values_into_chips(report, fill_ins, corr)
    assert [f['options'][0] for f in fill_ins] == ['10.3 mm', '5.4 mm', '18 mm']
    assert v.dropped_measurements("18 mm and 10.3 X 5..4 mm", report, fill_ins) == []
