"""Step 5 "Your materials": uploaded files and page links, the facts
extracted from them once by the model, and the "missing facts" log for a
question a reply rule recognized but could not answer. The model runs here
and nowhere else in this file's reach -- replies read company_facts only
(see outreach.compose_reply / reply_templates.answer_question)."""
from email import policy
from email.parser import BytesParser
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from . import llm as llm_api
from .db import connect, now

MAX_SIZE = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = {'.pdf', '.docx', '.xlsx', '.csv', '.txt', '.png', '.jpg', '.jpeg'}

CATEGORIES = (
    ('licenses_insurance', 'Licenses & insurance'),
    ('services_included', "What's included"),
    ('pricing', 'Prices & pricing rules'),
    ('start_timelines', 'Start timelines'),
    ('contract_terms', 'Contract terms'),
    ('payment', 'Payment'),
    ('guarantees', 'Guarantees'),
    ('service_area', 'Service area'),
    ('differentiators', 'Differentiators'),
    ('case_studies', 'Recommendations & case studies'),
    ('team_contacts', 'Team & contacts'),
    ('other', 'Other'),
)
CATEGORY_LABELS = dict(CATEGORIES)
CATEGORY_KEYS = [key for key, _ in CATEGORIES]

FACTS_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['facts'],
    'properties': {'facts': {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False, 'required': ['category', 'answer'],
        'properties': {
            'category': {'type': 'string', 'enum': CATEGORY_KEYS},
            'question': {'type': 'string'},
            'answer': {'type': 'string'},
        }}}}}


def parse_multipart(content_type, body):
    """Like contacts.multipart_fields, but keeps each part's raw bytes
    (never force-decoded as text) plus its filename/content-type -- a
    materials upload can be a PDF, a spreadsheet or an image, none of
    which is valid UTF-8."""
    message = BytesParser(policy=policy.default).parsebytes(
        b'Content-Type: ' + content_type.encode() + b'\r\nMIME-Version: 1.0\r\n\r\n' + body)
    if not message.is_multipart():
        raise HTTPException(400, 'Invalid upload form')
    fields = {}
    for part in message.iter_parts():
        key = part.get_param('name', header='content-disposition')
        if not key or key in fields:
            raise HTTPException(400, 'Invalid upload fields')
        fields[key] = {'filename': part.get_filename(), 'content_type': part.get_content_type(),
                       'data': part.get_payload(decode=True) or b''}
    return fields


def materials_dir(settings):
    path = Path(settings.db_path).resolve().parent / 'materials'
    path.mkdir(parents=True, exist_ok=True)
    return path


def validate_upload(filename, size):
    ext = Path(filename or '').suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return 'That file type is not supported.'
    if size > MAX_SIZE:
        return 'Files must be 10 MB or smaller.'
    return None


def add_file(settings, business_id, filename, content_type, data):
    error = validate_upload(filename, len(data))
    if error:
        return None, error
    material_id = str(uuid4())
    safe_name = Path(filename or 'material').name
    target_dir = materials_dir(settings) / business_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f'{material_id}__{safe_name}'
    target.write_bytes(data)
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO materials(id,business_id,kind,filename,path,content_type,size_bytes,status,"
                   "created_at) VALUES (?,?,'file',?,?,?,?,'pending',?)",
                   (material_id, business_id, filename, str(target), content_type, len(data), now()))
    return material_id, None


def add_link(settings, business_id, url):
    url = (url or '').strip()
    if not url:
        return None, 'Enter a page link.'
    material_id = str(uuid4())
    with connect(settings.db_path) as db:
        db.execute("INSERT INTO materials(id,business_id,kind,url,status,created_at) "
                   "VALUES (?,?,'link',?,'pending',?)", (material_id, business_id, url, now()))
    return material_id, None


def _readable_text(material):
    """Plain text this one material gives the model to read. Only the
    formats that already are text (txt, csv) or a page link's own fetch --
    no OCR, no office-document parsing."""
    if material['kind'] == 'link':
        from . import collect
        return collect.fetch_text(material['url'])
    path = Path(material['path'])
    if path.suffix.lower() in {'.txt', '.csv'}:
        try:
            return path.read_text(errors='ignore')
        except OSError:
            return ''
    return ''


def extract(settings, business_id, material_id, *, llm=None):
    """The one model call this material ever gets: pull structured facts
    into company_facts. A format this module cannot read as text (a PDF, a
    spreadsheet, an image) is marked failed -- the owner adds that fact by
    hand in Settings rather than the agent guessing at an unread file."""
    with connect(settings.db_path) as db:
        material = db.execute('SELECT * FROM materials WHERE id=? AND business_id=?',
                              (material_id, business_id)).fetchone()
    if not material:
        raise HTTPException(404, 'Material not found')
    material = dict(material)
    text = _readable_text(material)
    if not text.strip():
        with connect(settings.db_path) as db:
            db.execute("UPDATE materials SET status='failed', error=? WHERE id=?",
                       ('Nothing readable was found here -- add its facts by hand below.', material_id))
        return []
    from . import outreach
    from .keys import ProviderKeyError
    try:
        answer = (llm or llm_api.ask)(
            outreach.prompt('facts_extract.md'), text[:20000],
            schema=FACTS_SCHEMA, purpose='facts_extract', business_id=business_id)
    except ProviderKeyError:
        with connect(settings.db_path) as db:
            db.execute("UPDATE materials SET status='failed', error=? WHERE id=?",
                       ('Could not read this file just now -- add its facts by hand below.', material_id))
        return []
    rows = answer.get('facts') if isinstance(answer, dict) else None
    saved = []
    with connect(settings.db_path) as db:
        for item in (rows or []):
            fact_answer = ' '.join(str((item or {}).get('answer') or '').split())
            if not fact_answer:
                continue
            category = item.get('category') if item.get('category') in CATEGORY_KEYS else 'other'
            question = ' '.join(str(item.get('question') or '').split())
            fact_id = str(uuid4())
            db.execute('INSERT INTO company_facts(id,business_id,material_id,category,question,answer,created_at) '
                       'VALUES (?,?,?,?,?,?,?)',
                       (fact_id, business_id, material_id, category, question, fact_answer, now()))
            saved.append(fact_id)
        db.execute("UPDATE materials SET status='extracted' WHERE id=?", (material_id,))
    return saved


def list_materials(settings, business_id):
    with connect(settings.db_path) as db:
        rows = [dict(row) for row in db.execute(
            'SELECT * FROM materials WHERE business_id=? ORDER BY created_at DESC', (business_id,))]
        for row in rows:
            row['fact_count'] = db.execute(
                'SELECT COUNT(*) AS n FROM company_facts WHERE material_id=?', (row['id'],)).fetchone()['n']
    return rows


def list_facts(settings, business_id):
    with connect(settings.db_path) as db:
        rows = [dict(row) for row in db.execute(
            'SELECT * FROM company_facts WHERE business_id=? ORDER BY category, created_at', (business_id,))]
        for row in rows:
            row['category_label'] = CATEGORY_LABELS.get(row['category'], row['category'])
            material = db.execute('SELECT filename, url FROM materials WHERE id=?',
                                  (row['material_id'],)).fetchone() if row['material_id'] else None
            row['source'] = (material['filename'] or material['url']) if material else None
    return rows


def delete_fact(settings, business_id, fact_id):
    with connect(settings.db_path) as db:
        db.execute('DELETE FROM company_facts WHERE id=? AND business_id=?', (fact_id, business_id))


def delete_material(settings, business_id, material_id):
    """Remove an uploaded file or link from Documents: its facts, its row, and
    (for an upload) the file on disk."""
    with connect(settings.db_path) as db:
        row = db.execute('SELECT * FROM materials WHERE id=? AND business_id=?', (material_id, business_id)).fetchone()
        if not row:
            return
        db.execute('DELETE FROM company_facts WHERE material_id=? AND business_id=?', (material_id, business_id))
        db.execute('DELETE FROM materials WHERE id=? AND business_id=?', (material_id, business_id))
    if row['kind'] == 'file' and row['path']:
        Path(row['path']).unlink(missing_ok=True)


def update_fact(settings, business_id, fact_id, answer):
    answer = ' '.join((answer or '').split())
    if not answer:
        return False
    with connect(settings.db_path) as db:
        db.execute('UPDATE company_facts SET answer=? WHERE id=? AND business_id=?',
                   (answer, fact_id, business_id))
    return True


def fact_for_category(settings, business_id, category):
    """The most recently added fact answer for this category, or None --
    the one thing a recognized, category-matched question is answered
    with, verbatim, no model."""
    if not category:
        return None
    with connect(settings.db_path) as db:
        row = db.execute(
            'SELECT answer FROM company_facts WHERE business_id=? AND category=? '
            'ORDER BY created_at DESC LIMIT 1', (business_id, category)).fetchone()
    return row['answer'] if row else None


def log_missing(settings, business_id, person_id, category):
    with connect(settings.db_path) as db:
        db.execute('INSERT INTO missing_facts(id,business_id,person_id,category,asked_by,created_at) '
                   'VALUES (?,?,?,?,?,?)',
                   (str(uuid4()), business_id, person_id,
                    category or 'other', _asked_by(db, person_id), now()))


def _asked_by(db, person_id):
    if not person_id:
        return ''
    row = db.execute('SELECT name, email FROM people WHERE id=?', (person_id,)).fetchone()
    if not row:
        return ''
    return (row['name'] or '').strip() or (row['email'] or '').strip()


def list_missing(settings, business_id):
    from . import board
    with connect(settings.db_path) as db:
        rows = [dict(row) for row in db.execute(
            'SELECT * FROM missing_facts WHERE business_id=? ORDER BY created_at DESC LIMIT 50', (business_id,))]
    for row in rows:
        row['category_label'] = CATEGORY_LABELS.get(row['category'], row['category'])
        row['asked_date'] = board.human_day(row['created_at'], settings)
    return rows
