"""
Public Routes

Flask blueprint for publicly accessible content previews.
These routes do NOT require authentication and are designed for SEO crawling
and social sharing.

URL structure:
  /case-library             — public case browse page
  /case-library/<int:id>    — public case preview page
"""

import json
import os
from flask import Blueprint, render_template, abort, redirect

from models import db, Case, CaseImage, CaseStatus

# ── Static data directory ──
_DATA_DIR = os.path.join(os.path.dirname(__file__), 'static', 'data')

def _load_json(filename):
    path = os.path.join(_DATA_DIR, filename)
    if os.path.exists(path):
        with open(path, 'r') as f:
            return json.load(f)
    return {}

# OSCE guide data loaded per-request (admin can edit via static content editor)
_OSCE_GUIDE_JSON = os.path.join(_DATA_DIR, 'osce_guide.json')
_osce_cache = {'data': None, 'mtime': 0}

def _load_osce_guide():
    """Load osce_guide.json with file-mtime caching — refreshes when admin edits the file."""
    try:
        mt = os.path.getmtime(_OSCE_GUIDE_JSON)
    except OSError:
        return {}
    if _osce_cache['data'] is not None and mt == _osce_cache['mtime']:
        return _osce_cache['data']
    with open(_OSCE_GUIDE_JSON, 'r') as f:
        _osce_cache['data'] = json.load(f)
    _osce_cache['mtime'] = mt
    return _osce_cache['data']

public_bp = Blueprint('public', __name__)


@public_bp.route('/case-library')
def case_library():
    """Public case library browse page — published cases only."""
    cases = Case.query.filter_by(
        status=CaseStatus.PUBLISHED
    ).order_by(Case.created_at.desc()).all()

    # Attach first thumbnail to each case for card display
    for case in cases:
        first_img = CaseImage.query.filter_by(case_id=case.id).first()
        case._thumb = first_img.image_thumbnail_url if first_img and first_img.image_thumbnail_url else None

    return render_template('public_case_library.html', cases=cases,
                           articles=CASE_LIBRARY_ARTICLES)


@public_bp.route('/case-library/<int:case_id>')
def case_preview(case_id):
    """Public case preview — published cases only, gated content."""
    case = Case.query.filter_by(
        id=case_id, status=CaseStatus.PUBLISHED
    ).first_or_404()

    # Fetch images (limit to 3 for preview)
    images = CaseImage.query.filter_by(
        case_id=case.id
    ).limit(3).all()

    # Full discussion — educational content is free, AI features are paid
    discussion_html = case.discussion or ''

    # Questions for display
    question_count = len(case.question_items) if case.question_items else 0

    return render_template('public_case_preview.html',
                           case=case,
                           images=images,
                           discussion_html=discussion_html,
                           question_count=question_count)


# Public teaching articles (static templates), listed at /articles and
# under Learn > Articles in the menu.
ARTICLES = {
    'cbct-wisdom-tooth-ian-assessment': {
        'template': 'articles/cbct_wisdom_tooth_ian.html',
        'title': 'Wisdom teeth on CBCT: Winter, Pell & Gregory and the IAN canal',
        'summary': 'Angle, depth and ramus space; the 7 OPG warning signs; the CBCT nerve-risk classes; roots, the second molar, the lingual plate and upper 8s near the sinus.',
        'topic': 'CBCT reporting',
    },
    'cbct-visual-skeletal-class': {
        'template': 'articles/cbct_visual_skeletal_class.html',
        'title': "Skeletal class on CBCT: describe it, don't measure it",
        'summary': 'A-point and B-point, the visual Class I / II / III guide, and the four genioplasty deal-breakers.',
        'topic': 'CBCT reporting',
    },
    'skeletal-class-cephalometric-measurements': {
        'template': 'articles/skeletal_class_measurements.html',
        'title': 'Skeletal class measurements: SNA, SNB, ANB and Wits',
        'summary': 'The landmarks, normal values and limits of the classic cephalometric numbers.',
        'topic': 'CBCT reporting',
    },
}
CASE_LIBRARY_ARTICLES = ARTICLES  # Case Library page still shows a short strip


@public_bp.route('/articles')
def articles_index():
    """Public index of teaching articles (SEO)."""
    return render_template('public_articles.html', articles=ARTICLES)


@public_bp.route('/articles/<slug>')
def article_page(slug):
    """Public teaching article (SEO)."""
    art = ARTICLES.get(slug)
    if not art:
        abort(404)
    return render_template(art['template'])


@public_bp.route('/case-library/articles/<slug>')
def case_library_article(slug):
    """Old article address: permanent redirect to /articles/<slug>."""
    if slug not in ARTICLES:
        abort(404)
    return redirect(f'/articles/{slug}', code=301)


@public_bp.route('/contrast-reaction-card')
def contrast_reaction_card():
    """Public contrast reaction card — ACR-aligned quick reference."""
    return render_template('contrast_reaction_card.html')


@public_bp.route('/vetting-essentials')
def vetting_essentials():
    """Public vetting essentials card — CT contrast phases, timing, oral/rectal, liver supply."""
    return render_template('vetting_essentials.html')


@public_bp.route('/paediatric-ct-protocols')
def paediatric_ct_protocols():
    """Public interactive paediatric CT protocol reference page."""
    return render_template('paediatric_ct_protocols.html')


def _normalize_views(views):
    """Convert any views format (old dict, new array, string) to array of {name, description}."""
    # Already an array — return as-is
    if isinstance(views, list):
        return views
    # Old dict format: {obtained, notes, why_this_view, additional_views}
    if isinstance(views, dict):
        result = []
        obtained = views.get('obtained', '')
        # Try notes field (may have newlines)
        notes = views.get('notes', '')
        if notes and '\n' in notes:
            for line in notes.split('\n'):
                line = line.strip()
                if not line:
                    continue
                parts = line.split(' — ', 1)
                if len(parts) == 2:
                    result.append({'name': parts[0].strip(), 'description': parts[1].strip()})
                else:
                    result.append({'name': '', 'description': line})
            return result
        # Legacy fields or single paragraph notes — return as single item
        desc_parts = []
        if notes:
            desc_parts.append(notes)
        elif views.get('why_this_view'):
            desc_parts.append(views['why_this_view'])
        if views.get('additional_views'):
            desc_parts.append(views['additional_views'])
        desc = ' '.join(desc_parts)
        if obtained or desc:
            result.append({'name': obtained or 'Standard view', 'description': desc})
        return result
    return []


@public_bp.route('/osce-radiology-guide')
def osce_radiology_guide():
    """Public OSCE radiology guide — interactive cases for 3rd year medical students."""
    from models import OsceCase, OsceCaseImage
    # Published cases from DB
    db_cases = OsceCase.query.filter_by(is_published=True)\
        .order_by(OsceCase.modality, OsceCase.sort_order, OsceCase.code).all()

    cases_json = []
    for c in db_cases:
        images = [{
            'id': img.id,
            'url': img.image_url,
            'thumbnail': img.image_thumbnail_url,
            'description': img.image_description,
            'attribution': img.attribution,
            'source_url': img.source_url,
            'is_annotated': img.is_annotated or False,
            'paired_image_id': img.paired_image_id,
        } for img in c.images.order_by(OsceCaseImage.sort_order).all()]

        # Try to use structured osce_data JSON, fall back to content_html
        osce_data = c.get_osce_data()
        cases_json.append({
            'id': c.code,
            'db_id': c.id,
            'diagnosis': c.diagnosis,
            'modality': osce_data.get('modality', c.modality).lower().replace(' x-ray', '').replace('x-ray', '').replace(' ', '_'),
            'category': c.category,
            'difficulty': c.difficulty or 'Moderate',
            'views': _normalize_views(osce_data.get('views', {})),
            'tags': osce_data.get('tags', {}),
            'osce': osce_data.get('osce', {}),
            'explanation': osce_data.get('explanation', {}),
            'teaching_points': osce_data.get('teaching_points', []),
            'visual_hook': osce_data.get('visual_hook', ''),
            'images': images,
            'content_html': c.content_html or '',
            'linked_case_ids': c.get_linked_case_ids(),
            'reference_links': c.get_reference_links(),
        })

    # Merge: DB cases override prototype cases, static data stays
    guide_data = dict(_load_osce_guide())
    if cases_json:
        guide_data['prototypeCases'] = cases_json
    # If no DB cases yet, keep the prototype cases from JSON for demo

    return render_template('osce_radiology_guide.html',
                           osce_data=guide_data)


