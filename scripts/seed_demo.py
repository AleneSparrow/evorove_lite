#!/usr/bin/env python3
"""Seed a demo business with ~25 demo contacts, some correspondence, a few
company facts and a couple of missing facts -- for trying out or
screenshotting the site before real leads exist.

Safety:
- Refuses to run unless APP_BASE_URL (from .env / the environment, same as
  the real app reads it) is a local/dev address -- never evorove.com or a
  subdomain of it.
- Every demo email, website and source_url is on the .example domain,
  which is reserved for documentation and can never resolve to a real
  mailbox or site.

Run: .venv/bin/python scripts/seed_demo.py
"""
import sys
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import auth, facts  # noqa: E402
from app.db import connect, migrate, now  # noqa: E402
from app.settings import load  # noqa: E402

DEMO_EMAIL = 'owner@demo.example'
DEMO_PASSWORD = 'Demo password 123'
DEMO_BUSINESS_NAME = 'Northwind Studio (demo)'

# (company, industry, website, contact name, role, state, segment, pain, evidence, stage)
COMPANIES = [
    ('Reed Dental', 'Dentists', 'reeddental.example', 'Dana Reed', 'Owner', 'NY',
     'single-location dental clinics', 'front desk returns calls two days late', 'we call people back on Thursdays', 'in_progress'),
    ('Cole Dental', 'Dentists', 'coledental.example', 'Alex Cole', 'Office manager', 'TX',
     'single-location dental clinics', 'billing follow-up takes too long', 'we chase unpaid invoices by hand', 'in_progress'),
    ('Acme Plumbing', 'Plumbing Contractors', 'acmeplumbing.example', 'Jordan Reyes', 'Owner', 'TX',
     'residential plumbing', 'missed calls after hours', 'half our calls come in after 6pm', 'cold'),
    ('Summit Roofing Co', 'Roofing Contractors', 'summitroofing.example', 'Pat Summit', 'Owner', 'CO',
     'residential roofing', 'slow quote turnaround', 'estimates take us a week to send', 'cold'),
    ('Clearview Janitorial', 'Janitorial Services', 'clearviewjanitorial.example', 'Sam Clearview', 'Operations manager', 'OH',
     'commercial janitorial', 'no after-hours coverage', 'nobody answers the phone past 5', 'cold'),
    ('Bright Smiles Dental', 'Dentists', 'brightsmiles.example', 'Taylor Brighton', 'Office manager', 'FL',
     'single-location dental clinics', 'new patient intake is all paper', 'we still fax insurance forms', 'cold'),
    ('GreenScape Landscaping', 'Landscaping Services', 'greenscape.example', 'Morgan Green', 'Owner', 'AZ',
     'residential landscaping', 'seasonal scheduling chaos', 'spring books up in a day and we lose track', 'cold'),
    ('Northgate HVAC', 'HVAC Contractors', 'northgatehvac.example', 'Chris Gate', 'Owner', 'IL',
     'residential HVAC', 'emergency calls go to voicemail', 'we lose a third of night calls to voicemail', 'offer_made'),
    ('Lakeside Pest Control', 'Pest Control Services', 'lakesidepest.example', 'Riley Lake', 'Owner', 'MI',
     'residential pest control', 'no CRM, just a notebook', 'we track jobs in a paper notebook', 'cold'),
    ('Harbor Bookkeeping', 'Bookkeeping Services', 'harborbooks.example', 'Avery Harbor', 'Owner', 'WA',
     'small business bookkeeping', 'onboarding new clients is slow', 'it takes us two weeks to onboard a client', 'done'),
    ('Luxe Hair Studio', 'Hair Salons', 'luxehair.example', 'Jamie Luxe', 'Owner', 'CA',
     'independent hair salons', 'no-shows cost us revenue', 'no-shows run about 15% of bookings', 'cold'),
    ('IronPeak Gym', 'Fitness Centers', 'ironpeakgym.example', 'Drew Peak', 'Owner', 'CO',
     'boutique fitness studios', 'membership follow-up is manual', 'we call lapsed members one by one', 'in_progress'),
    ('Cascade Window Cleaning', 'Window Cleaning Services', 'cascadewindows.example', 'Robin Cascade', 'Owner', 'OR',
     'residential window cleaning', 'quoting takes a site visit every time', 'we drive out just to quote a job', 'cold'),
    ('Pinecrest Pool Service', 'Pool Cleaning Services', 'pinecrestpools.example', 'Casey Pine', 'Owner', 'FL',
     'residential pool service', 'route scheduling is all manual', 'we redo the route by hand every week', 'cold'),
    ('Vantage Auto Detailing', 'Automotive Detailing', 'vantageauto.example', 'Devon Vantage', 'Owner', 'TX',
     'mobile auto detailing', 'booking only happens by phone', 'if we miss the call we lose the job', 'cold'),
    ('Meridian Moving Co', 'Moving Services', 'meridianmoving.example', 'Jesse Meridian', 'Owner', 'NC',
     'local moving companies', 'estimates are inconsistent between reps', 'every rep quotes it differently', 'offer_made'),
    ('Oakhill Veterinary Clinic', 'Veterinary Services', 'oakhillvet.example', 'Charlie Oak', 'Practice manager', 'GA',
     'small-animal veterinary clinics', 'appointment reminders are manual', 'we call every patient the day before', 'cold'),
    ('Driftwood Catering', 'Catering Services', 'driftwoodcatering.example', 'Skyler Driftwood', 'Owner', 'WA',
     'event catering', 'lead follow-up falls through the cracks', 'we lose track of who we already quoted', 'cold'),
    ('Stonebridge Electric', 'Electrical Contractors', 'stonebridgeelectric.example', 'Reese Stone', 'Owner', 'PA',
     'residential electrical', 'estimates get lost in email', 'quotes get buried in somebody\'s inbox', 'in_progress'),
    ('Willowbrook Daycare', 'Child Day Care Services', 'willowbrookdaycare.example', 'Quinn Willow', 'Director', 'MN',
     'independent daycares', 'waitlist management is a spreadsheet', 'the waitlist is one giant spreadsheet', 'cold'),
    ('Redstone Masonry', 'Masonry Contractors', 'redstonemasonry.example', 'Harper Red', 'Owner', 'OH',
     'residential masonry', 'slow to respond to inquiries', 'it can take us three days to call back', 'cold'),
    ('Fernwood Tree Service', 'Tree Services', 'fernwoodtrees.example', 'Rowan Fern', 'Owner', 'OR',
     'residential tree service', 'storm-season call volume overwhelms us', 'after a storm the phone never stops', 'done'),
    ('Brightline Locksmith', 'Locksmiths', 'brightlinelocks.example', 'Sage Bright', 'Owner', 'TX',
     'residential & commercial locksmith', 'after-hours lockouts go unanswered', 'nobody covers the 2am lockout calls', 'cold'),
    ('Cobblestone Bakery Supply', 'Food Service Equipment Suppliers', 'cobblestonesupply.example', 'Emery Cobble', 'Owner', 'NY',
     'bakery equipment wholesale', 'quote requests pile up in one inbox', 'quote requests all land in one shared inbox', 'cold'),
    ('Evergreen Property Management', 'Property Management', 'evergreenpm.example', 'Finley Evergreen', 'Owner', 'CA',
     'small residential property management', 'tenant inquiries get mixed with spam', 'tenant emails get buried under spam', 'cold'),
]


def refuse_if_production(settings):
    host = (urlparse(settings.base_url).hostname or '').lower()
    if host == 'evorove.com' or host.endswith('.evorove.com'):
        print(f'Refusing to seed demo data: APP_BASE_URL looks like production ({settings.base_url}).',
              file=sys.stderr)
        sys.exit(1)


def seed(settings):
    migrate(settings.db_path)
    with connect(settings.db_path) as db:
        if db.execute('SELECT 1 FROM users WHERE email=?', (DEMO_EMAIL,)).fetchone():
            print(f'Demo account already exists ({DEMO_EMAIL}) -- nothing to do.')
            return

    owner_id = auth.signup(settings, DEMO_EMAIL, DEMO_PASSWORD, DEMO_BUSINESS_NAME)
    with connect(settings.db_path) as db:
        bid = db.execute('SELECT business_id FROM users WHERE id=?', (owner_id,)).fetchone()[0]
        db.execute(
            "UPDATE businesses SET plan='pro', subscription_status='active', niche='561720', "
            "search_keywords='[\"janitorial services\", \"office cleaning\", \"commercial cleaning\"]', "
            "postal_address='100 Main Street, Austin, TX 78701', sender_name='Alena', "
            "company_phone='555-0100', company_email=?, company_website='https://northwindstudio.example', "
            "service_area='Within 30 miles of Austin, TX.', "
            "price_rule='{\"unit\":\"visit\",\"price_per_unit\":120,\"minimum\":60}', "
            "offer_text='A follow-up agent that answers the phone and email so no lead goes cold.' WHERE id=?",
            (DEMO_EMAIL, bid))

        person_ids = []
        for i, (company, industry, website, contact, role, state, segment, pain, evidence, stage) in enumerate(COMPANIES):
            pid = str(uuid4())
            person_ids.append(pid)
            slug = website.split('.example')[0]
            email = f'{contact.split()[0].lower()}@{website}'
            db.execute(
                'INSERT INTO people(id,business_id,name,role,email,company,website,us_state,segment,pain,'
                'evidence_quote,source_url,stage,industry,phone,lead_source,created_at,updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (pid, bid, contact, role, email, company, f'https://{website}', state, segment, pain, evidence,
                 f'https://{website}/about', stage, industry, f'555-01{i:02d}', 'search', now(), now()))
            if stage != 'cold':
                db.execute(
                    "INSERT INTO messages(id,person_id,direction,subject,body,created_at,seen_at) VALUES (?,?,?,?,?,?,?)",
                    (str(uuid4()), pid, 'out', f'A quick question for {company}',
                     f"Hi {contact.split()[0]}, I noticed {pain} -- is that still costing you time?"
                     "\n\n--\nAlena\n100 Main Street, Austin, TX 78701\n"
                     f"Unsubscribe: https://northwindstudio.example/u/{slug}\n", now(), now()))
                db.execute(
                    "INSERT INTO messages(id,person_id,direction,body,created_at) VALUES (?,?,?,?,?)",
                    (str(uuid4()), pid, 'in', f"Thanks for reaching out -- yes, {evidence}.", now()))

        db.execute(
            "INSERT INTO company_facts(id,business_id,category,question,answer,created_at) VALUES (?,?,?,?,?,?)",
            (str(uuid4()), bid, 'licenses_insurance', 'Are you licensed and insured?',
             'Yes -- licensed in Texas and carrying $2M general liability insurance.', now()))
        db.execute(
            "INSERT INTO company_facts(id,business_id,category,question,answer,created_at) VALUES (?,?,?,?,?,?)",
            (str(uuid4()), bid, 'contract_terms', 'Is there a minimum contract?',
             'No long-term contract -- month to month, cancel any time.', now()))
        db.execute(
            "INSERT INTO company_facts(id,business_id,category,question,answer,created_at) VALUES (?,?,?,?,?,?)",
            (str(uuid4()), bid, 'payment', 'What payment methods do you take?',
             'Card or ACH, billed monthly.', now()))

    facts.log_missing(settings, bid, person_ids[0], 'guarantees')
    facts.log_missing(settings, bid, person_ids[7], 'differentiators')

    print(f'Seeded demo business {DEMO_BUSINESS_NAME!r} ({bid}) with {len(COMPANIES)} contacts.')
    print(f'Sign in at {settings.base_url}/login with {DEMO_EMAIL} / {DEMO_PASSWORD}')


def main():
    settings = load()
    refuse_if_production(settings)
    seed(settings)


if __name__ == '__main__':
    main()
