from flask import Flask, render_template, jsonify, request, redirect, url_for, abort, send_from_directory
from flask_cors import CORS
import os
import uuid
from datetime import datetime, timezone
from supabase import create_client, Client
from dotenv import load_dotenv
from werkzeug.utils import secure_filename
from google.cloud import storage
from google.oauth2 import service_account
import json
import requests
import hmac
import hashlib
import base64
from urllib.parse import quote, urlparse, unquote, parse_qs, urlencode, urlunparse
from html import unescape
from io import BytesIO
import re
import boto3
from bs4 import BeautifulSoup
from botocore.client import Config

load_dotenv()

app = Flask(__name__)
CORS(app)

# Disable caching for static files
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0

# Add no-cache headers for all responses
@app.after_request
def after_request(response):
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

# Configuration
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB

# Supabase configuration (for database)
SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_KEY = os.getenv('SUPABASE_KEY') or os.getenv('SUPABASE_ANON_KEY')
SUPABASE_SERVICE_ROLE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY')
SUPABASE_ACCESS_KEY_ID = os.getenv('SUPABASE_ACCESS_KEY_ID_BUCKET')
SUPABASE_SECRET_ACCESS_KEY = os.getenv('SUPABASE_ACCESS_KEY_BUCKET')

# GCP Storage configuration
GCP_BUCKET_NAME = os.getenv('GCP_BUCKET_NAME', 'highgate-avenue-images')
GCP_PROJECT_ID = os.getenv('GCP_PROJECT_ID')
GCP_CREDENTIALS_JSON = os.getenv('GCP_CREDENTIALS_JSON')
GCP_CREDENTIALS_PATH = os.getenv('GOOGLE_APPLICATION_CREDENTIALS')

# Initialize Supabase client
supabase: Client = None
supabase_storage: Client = None
if SUPABASE_URL and SUPABASE_KEY:
    try:
        # Prefer service role for server-side DB access (avoids RLS blocking reads like MWH products).
        db_key = SUPABASE_SERVICE_ROLE_KEY or SUPABASE_KEY
        supabase = create_client(SUPABASE_URL, db_key)
        # Keep a dedicated client for storage in case you want different keys later.
        supabase_storage = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY) if SUPABASE_SERVICE_ROLE_KEY else supabase
        if not SUPABASE_SERVICE_ROLE_KEY:
            app.logger.warning(
                "SUPABASE_SERVICE_ROLE_KEY not set. DB reads/writes may be restricted by RLS, and storage uploads may fail."
            )
    except Exception as e:
        import logging
        logging.warning(f"Supabase client not available: {e}. DB features (plans, upload) will be disabled.")
        supabase = None
        supabase_storage = None

# Initialize GCP Storage client
gcp_storage_client = None
gcp_bucket = None

def init_gcp_storage():
    global gcp_storage_client, gcp_bucket
    try:
        credentials = None
        if GCP_CREDENTIALS_PATH and os.path.exists(GCP_CREDENTIALS_PATH):
            credentials = service_account.Credentials.from_service_account_file(
                GCP_CREDENTIALS_PATH
            )
        elif GCP_CREDENTIALS_JSON:
            try:
                creds_dict = json.loads(GCP_CREDENTIALS_JSON)
                credentials = service_account.Credentials.from_service_account_info(creds_dict)
            except json.JSONDecodeError:
                if os.path.exists(GCP_CREDENTIALS_JSON):
                    credentials = service_account.Credentials.from_service_account_file(
                        GCP_CREDENTIALS_JSON)
        else:
            credentials = None
        
        if credentials:
            gcp_storage_client = storage.Client(credentials=credentials, project=GCP_PROJECT_ID)
        else:
            gcp_storage_client = storage.Client(project=GCP_PROJECT_ID)
        
        gcp_bucket = gcp_storage_client.bucket(GCP_BUCKET_NAME)
        app.logger.info(f"GCP Storage initialized with bucket: {GCP_BUCKET_NAME}")
    except Exception as e:
        app.logger.error(f"Failed to initialize GCP Storage: {str(e)}")
        gcp_storage_client = None
        gcp_bucket = None

init_gcp_storage()

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def upload_to_supabase_storage_s3(file_content, file_path, content_type, bucket_name='image_hosting_bucket'):
    if not SUPABASE_ACCESS_KEY_ID or not SUPABASE_SECRET_ACCESS_KEY:
        raise ValueError("Supabase storage access keys not configured")

    project_ref = SUPABASE_URL.replace('https://', '').replace('.supabase.co', '')
    endpoint_url = f"https://{project_ref}.storage.supabase.co/storage/v1/s3"
    s3_client = boto3.client(
        's3',
        endpoint_url=endpoint_url,
        aws_access_key_id=SUPABASE_ACCESS_KEY_ID,
        aws_secret_access_key=SUPABASE_SECRET_ACCESS_KEY,
        config=Config(
            signature_version='s3v4',
            s3={
                'addressing_style': 'path'
            }
        )
    )

    file_obj = BytesIO(file_content)
    try:
        s3_client.put_object(
            Bucket=bucket_name,
            Key=file_path,
            Body=file_obj,
            ContentType=content_type
        )
        class MockResponse:
            status_code = 200
            text = "Upload successful"
        return MockResponse()
    except Exception as e:
        error_msg = str(e)
        if hasattr(e, 'response'):
            error_msg = f"{error_msg} - {e.response.get('Error', {}).get('Message', '')}"
        raise Exception(f"Upload failed: {error_msg}")

# ---------- Design Sections ----------

DESIGN_SECTIONS = {
    'entrance': {
        'label': 'Entrance',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/entrance/entrance_hall_2.JPG', 'alt': 'Entrance hall'},
        ],
    },
    'hallway': {
        'label': 'Hallway',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/hallway/hallway.PNG', 'alt': 'Hallway'},
        ],
    },
    'bathroom': {
        'label': 'Bathroom',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/bathroom/IMG_5212.PNG', 'alt': 'Bathroom'},
        ],
    },
    'master-bedroom': {
        'label': 'Master bedroom',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/main_bedroom/master_bedroom.PNG', 'alt': 'Master bedroom'},
        ],
    },
    'en-suite': {
        'label': 'En suite',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/en_suite/ensuite_idea.PNG', 'alt': 'En suite bathroom'},
        ],
    },
    'nursery': {
        'label': 'Nursery',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/nursery/nursery.jpg', 'alt': 'Nursery'},
        ],
    },
    'study': {
        'label': 'Study',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/study/study_1.jpg', 'alt': 'Study'},
        ],
    },
    'living-room': {
        'label': 'Living Room',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/living_room/living_room.jpg', 'alt': 'Living room'},
        ],
    },
    'kitchen': {
        'label': 'Kitchen',
        'layout': 'double',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/kitchen/full_living_room_kitchen.JPG', 'alt': 'Kitchen and living area'},
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/kitchen/kitchen_ha7.png', 'alt': 'Kitchen'},
        ],
    },
    'dining-room': {
        'label': 'Dining Room',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/dining_room/dining_room.jpg', 'alt': 'Dining room'},
        ],
    },
    'garden': {
        'label': 'Garden',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/garden/garden.PNG', 'alt': 'Garden'},
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/garden/Gemini_Generated_Image_x1wdzx1wdzx1wdzx.png', 'alt': 'Garden — patio and studio'},
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/garden/garden_re_design.png', 'alt': 'Garden redesign'},
        ],
    },
    'summer-house': {
        'label': 'Summer house',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/summer_house/summer_house.PNG', 'alt': 'Summer house'},
        ],
    },
    'exterior': {
        'label': 'Exterior',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/Outside.png', 'alt': 'Highgate Avenue Exterior'},
        ],
    },
    'stairs': {
        'label': 'Stairs into entrance',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/stairs/stairs.jpg', 'alt': 'Stairs into entrance'},
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/stairs/WhatsApp%20Image%202026-06-15%20at%2021.56.37.jpeg', 'alt': 'Entrance path and steps'},
        ],
    },
    'floor-plans': {
        'label': 'Floor plans',
        'layout': 'double',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/floor_plans/old_floor_plan.PNG', 'alt': 'Original floor plan'},
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/floor_plans/floor_plan_clear.PNG', 'alt': 'New floor plan'},
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/designs/floor_plans/WhatsApp%20Image%202026-06-11%20at%2007.12.47.jpeg', 'alt': 'Floor plan — drainage and utility'},
        ],
    },
}

DESIGN_SECTIONS_ORDER = [
    'entrance',
    'hallway',
    'bathroom',
    'master-bedroom',
    'en-suite',
    'nursery',
    'study',
    'living-room',
    'kitchen',
    'dining-room',
    'garden',
    'summer-house',
    'exterior',
    'stairs',
    'floor-plans',
]
SECTIONS_FOR_INDEX = {k: v for k, v in DESIGN_SECTIONS.items() if k not in ['exterior', 'bathroom']}

SECTION_TO_PRODUCT_ROOM = {
    'kitchen': 'Kitchen',
    'living-room': 'Living Room',
    'dining-room': 'Dining Room',
    'hallway': 'Hallway',
    'stairs': 'Stairways',
    'entrance': 'Entrance',
    'master-bedroom': 'Bedroom',
    'bathroom': 'Bathroom',  # Bathroom tab shows all bathroom-related items
    'en-suite': 'Bathroom',  # En suite also shows bathroom items
    'nursery': 'Nursery',
    'study': 'Study',
    'garden': 'Garden',
    'summer-house': 'Summerhouse',
    'exterior': 'Other',
    'floor-plans': None,
}

PHOTO_GALLERY_IMAGES = [
    'https://lh3.googleusercontent.com/pw/AP1GczOaS680Rqz3FFkCFAvoHVOWt9pBt-5VVum6ImwMnUq5pAOg4nd0C3URSoMeOGIcTebrDBBMTDWLlVdXXAX7r86EUI7MHFelVYFleB2ej2kIKPpBDwH1=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczNT33XahF_QttIYcsIqdeTYRyQj8Syja8L4QL2F6h4qoJzq7Ox7ViZNSjc8vmCWgeNPA3QKM2QvZEJ5hLq-MRToOARebPpB1LBkkZRjO8te16g6mU0J=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczN4v63RiKGJ3X9v2U3IrXBJEPenMPEP8ZIyFD2ga0bP4i59ntqpIH0ueMuITtxzom_e7FmwUCmP0RO5Jz09cozEMBAioCTP1lcZsEvFgjqZRRJVZxnP=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczPyGfODvUz0Y0S-cJH7sD0osx2lqZ9cCFk09gP8BRR40DXaUQDnI_D4RE9efF2dtMLV4vP--s44gxN-Ukm2y5PHO-hwL5oaTG-UjtS238RxWiHO_hyi=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczPMf8KKoJEV5yBx68SS87TlTT8y6smz5UgVuuhb_wiXJF3FLy5C1D28oZvGz37wr45rUEliorV8Xm8x6-BiqP3xXImbtzWlYOwSjJaqg1qpBiy4eYbG=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczPUW3klwn3u2QlIB3KUKSWGXqKqwHVCML-5EbvdbCkGIVpvjZJuleVQRqM6A3FRvgVL3HYHqLwuDzYNYJSqwfRYI3w-pVIF30E1xUEJXGPLwd3MgG3V=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczPK0RfNQW5ELsMwczKkdHQ6mFJ3igANZ7AE7W6kIsT1Waemp_LoLy5LQibfmfiuuzet9axod0CegzvbFpQLEFYVUM9nNEPUmL6U5Q8AWSy2x0Bcpgsm=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczM4mI6ykjXP2s_VjOD89aThT4cegBli2uXiLIGvdaE_Txuabgk1BtZrTthPEY7-hBRCCbexOzWvKU--Tnt8i-mK7Oa2xDLhbYxs4tEprpfD0PEGDGfr=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczN16hmix--Jmh507geajjgVajUkMiGWsI2RBWirLKqqUAMGDMzAIPGCTMkDscmnrgYrNL7pITRyrIir8ecVeSmOKgpxgDmXXnnVh1GUVJgK7PFHWVZr=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczMSo50P_s1z8BchGYEqNA5ln-L2U0zLMDgLJOVXzFbL0yk8pktMrTDP94Ost4XhOR0zph6uh2MO2px9za3kOJ3HwnxWv1ZfC3bNhL3wxYGtRfyU7VeR=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczOK6WuKPb9f5YX0oyDfMB8zZ3E1Za2vZjKbvHDHQzIwfDrcil2g2VaSywyDC0tqz4ycQhLntMlx8VNGYnqFBph_Y7RdFuOCiX4sA0EsVnXelCA6zq3u=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczM6bS2Xne34-6tWII2FMtB-SnRJRcQ3JdEZzCUxQhS5OWMT_rto-AdIDXXwQ4II9OM0W5ZYhhVj3JwWbfqQ1p3Wuv4myzCPEz2zFJoT1yAv7bgvyD2c=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczNZqCcmbRYCcUwDxVo2RiTeTxZKzBcqUm4Cte0hxxYr_doQnb99nZdfOtjDemiR5fHROBXW4ZqNbwx6GlbtsoxIh5uHClPbFDSiVJZpvhDrpabt2DqU=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczNlqHj7tWigRYxq9FWJfhUobhqHjw2XHSdtZFzxBMfSpfMEj8hMz-JV609234JlKkJfgAPh79JQFj7GhpLzDBKIcCL3vqHi07BSuCpUQNOb4CJNng1D=w1920-h1080',
    'https://lh3.googleusercontent.com/pw/AP1GczPNHiuCNjVAUU9q7uM-7BoGhdMPC5hXHLD0GdVFNf68hR1NIXYSNqi_x34QNYiFaYYv4Cjqtca4dxzJ2I20EpO4tUer48R_kTKV0eTyx94E3-7lyy6E=w1920-h1080',
]

# ---------- MUSWELL HILL DESIGN SECTIONS (Equivalent to DESIGN_SECTIONS) ----------

MUSWELL_HILL_DESIGN_SECTIONS = {
    'front-room': {
        'label': 'Front Room',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/muswell-hill/front_room/Screenshot%202026-02-19%20at%2013.11.10.png', 'alt': 'Front Room 1'},
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/muswell-hill/front_room/Screenshot%202026-02-19%20at%2013.13.56.png', 'alt': 'Front Room 2'},
        ],
    },
    'kitchen': {
        'label': 'Kitchen',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/muswell-hill/kitchen/Screenshot%202026-02-19%20at%2013.12.20.png', 'alt': 'Kitchen Main'}      ],
    },
    'bathroom': {
        'label': 'Bathroom',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/muswell-hill/bathroom/Screenshot%202026-02-19%20at%2013.11.56.png', 'alt': 'Bathroom Main'},
        ],
    },
    'bedroom': {
        'label': 'Bedroom',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/muswell-hill/bedroom/Screenshot%202026-02-19%20at%2013.16.49.png', 'alt': 'Bedroom View 1'},
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/muswell-hill/bedroom/Screenshot%202026-02-19%20at%2013.12.11.png', 'alt': 'Bedroom View 2'},
        ],
    },
    'nursery': {
        'label': 'Nursery',
        'layout': 'single',
        'images': [
            {'url': 'https://storage.googleapis.com/highgate-avenue-designs/muswell-hill/nursery/Screenshot%202026-02-19%20at%2013.17.05.png', 'alt': 'Nursery'},
        ],
    },
    'study': {
        'label': 'Study',
        'layout': 'single',
        'images': [],
    },
}

MUSWELL_HILL_DESIGN_SECTIONS_ORDER = [
    'front-room', 'kitchen', 'bathroom', 'bedroom', 'nursery', 'study'
]

# Also keep legacy MUSWELL_HILL_ROOMS for existing GCS routes/API:
MUSWELL_HILL_ROOMS = {
    'front-room': {'label': 'Front Room', 'prefix': 'muswell-hill/front_room'},
    'kitchen': {'label': 'Kitchen', 'prefix': 'muswell-hill/kitchen'},
    'bathroom': {'label': 'Bathroom', 'prefix': 'muswell-hill/bathroom'},
    'bedroom': {'label': 'Bedroom', 'prefix': 'muswell-hill/bedroom'},
    'nursery': {'label': 'Nursery', 'prefix': 'muswell-hill/nursery'},
    'study': {'label': 'Study', 'prefix': 'muswell-hill/study'},
}
MUSWELL_HILL_BUCKET = 'highgate-avenue-designs'

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'favicon.ico', mimetype='image/vnd.microsoft.icon')

@app.route('/')
def index():
    """Render the main page with all design sections (exterior only on its own tab)."""
    return render_template(
        'index.html',
        sections=SECTIONS_FOR_INDEX,
        section_filter=None,
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
        show_photo_gallery=False,
        product_room_filter=None,
        room_slug=None,
    )

@app.route('/categorize/')
def categorize():
    return render_template(
        'categorize.html',
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
    )

@app.route('/jobs/')
def jobs():
    return render_template(
        'jobs.html',
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
    )


@app.route('/work/')
def work():
    """Work / job hunt page: thoughts and jobs seen."""
    return render_template('work.html')


@app.route('/events/')
def events():
    """Events page: calendar of upcoming events + curated things to do per city."""
    return render_template('events.html')


@app.route('/cars/')
def cars():
    """Cars shortlist with Autotrader import."""
    return render_template('cars.html')


@app.route('/travel/')
def travel():
    """Travel trips with locations and stay options."""
    return render_template('travel.html')


@app.route('/presents/')
def presents():
    """Gift ideas: ha_products with is_present, grouped by recipient."""
    return render_template('presents.html')


@app.route('/api/work-thoughts', methods=['GET'], strict_slashes=False)
def get_work_thoughts():
    """List all work thoughts from ha_work_thoughts. Optional query: category=."""
    if not supabase:
        return jsonify([]), 200
    try:
        query = supabase.table('ha_work_thoughts').select('*').order('created_at', desc=True)
        category = request.args.get('category', '').strip()
        if category:
            query = query.eq('category', category)
        r = query.execute()
        return jsonify(r.data or []), 200
    except Exception as e:
        app.logger.error(f"Error fetching work thoughts: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/work-thoughts', methods=['POST'], strict_slashes=False)
def create_work_thought():
    """Create a work thought (comment, category)."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        comment = (data.get('comment') or '').strip()
        if not comment:
            return jsonify({'error': 'Comment is required'}), 400
        payload = {
            'comment': comment,
            'category': (data.get('category') or '').strip() or None,
        }
        r = supabase.table('ha_work_thoughts').insert(payload).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f"Error creating work thought: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/work-thoughts/<int:thought_id>', methods=['DELETE'])
def delete_work_thought(thought_id):
    """Delete a work thought by id."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_work_thoughts').delete().eq('id', thought_id).execute()
        return jsonify({'ok': True}), 200
    except Exception as e:
        app.logger.error(f"Error deleting work thought: {e}")
        return jsonify({'error': str(e)}), 500


_CAR_LISTING_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'en-GB,en;q=0.9',
    'Accept-Encoding': 'gzip, deflate',
}


def _car_preview_is_usable(data):
    if not isinstance(data, dict):
        return False
    return bool((data.get('title') or '').strip() or data.get('price') or data.get('price_amount'))


def _parse_mileage_amount(mileage_text):
    if not mileage_text:
        return None
    m = re.search(r'([\d,]+)', str(mileage_text))
    if not m:
        return None
    try:
        return int(m.group(1).replace(',', ''))
    except ValueError:
        return None


def _coerce_int(value):
    if value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _parse_html_dt_dd(html):
    """Return {label: value} from <dt>/<dd> pairs in HTML."""
    if not html:
        return {}
    out = {}
    for dt, dd in re.findall(r'<dt[^>]*>([^<]+)</dt>\s*<dd[^>]*>([^<]+)</dd>', html, re.I | re.S):
        label = re.sub(r'\s+', ' ', dt).strip()
        value = re.sub(r'\s+', ' ', dd).strip()
        if label:
            out[label] = value
    return out


def _looks_like_uk_registration(value):
    return bool(value and re.match(r'^[A-Z]{2}\d{2}[A-Z]{3}$', value.strip().upper()))


def _autotrader_advert_id_from_url(url):
    if not url:
        return None
    m = re.search(r'autotrader\.co\.uk/car-details/(\d+)', url, re.I)
    return m.group(1) if m else None


def _carwow_deal_id_from_url(url):
    if not url:
        return None
    m = re.search(r'quotes\.carwow\.co\.uk/deals/([a-f0-9]+)', url, re.I)
    return m.group(1) if m else None


def _cazoo_listing_id_from_url(url):
    if not url:
        return None
    m = re.search(r'cazoo\.co\.uk/cars-for-sale/(\d+)', url, re.I)
    return m.group(1) if m else None


def _cazoo_page_is_blocked(html, status_code=None):
    if status_code in (403, 429):
        return True
    if not html or len(html) < 5000:
        return True
    lower = html.lower()
    if 'vercel security checkpoint' in lower or 'security checkpoint' in lower:
        return True
    if 'application/ld+json' not in html and 'cars-for-sale' not in lower:
        return True
    return False


def _cazoo_meta_content(html, name):
    if not html:
        return None
    m = re.search(rf'<meta[^>]+name="{re.escape(name)}"[^>]+content="([^"]+)"', html, re.I)
    if not m:
        m = re.search(rf'<meta[^>]+content="([^"]+)"[^>]+name="{re.escape(name)}"', html, re.I)
    return m.group(1).strip() if m else None


def _cazoo_embedded_value(html, key):
    if not html:
        return None
    m = re.search(rf'\\"{re.escape(key)}\\":\\"([^\\"]+)\\"', html)
    if m:
        return m.group(1)
    m = re.search(rf'\\"{re.escape(key)}\\":(\d+)', html)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return m.group(1)


def _cazoo_fetch_html(clean_url):
    session = requests.Session()
    session.headers.update(_CAR_LISTING_HEADERS)
    try:
        session.get('https://www.cazoo.co.uk/', timeout=15)
    except Exception:
        pass
    return session.get(clean_url, headers={'Referer': 'https://www.cazoo.co.uk/'}, timeout=18)


def _parse_cazoo_html(html, clean_url, listing_id):
    product_ld = None
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', html, re.I | re.S):
        try:
            data = json.loads(m.group(1))
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(data, dict) and data.get('@type') == 'Product':
            product_ld = data
            break

    make = _cazoo_embedded_value(html, 'vehicleMake') or ((product_ld or {}).get('brand') or {}).get('name')
    model = _cazoo_embedded_value(html, 'vehicleModel') or (product_ld or {}).get('model')
    make = (make or '').strip() or None
    model = (model or '').strip() or None

    title = _cazoo_embedded_value(html, 'vehicleTitle') or (product_ld or {}).get('name')
    if not title:
        h1_match = re.search(r'<h1[^>]*>(.*?)</h1>', html, re.I | re.S)
        if h1_match:
            title = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', h1_match.group(1))).strip()
    title = (title or '').strip() or None

    year = _coerce_int(_cazoo_embedded_value(html, 'vehicleYear'))
    if year is None and title:
        ym = re.match(r'^(\d{4})\b', title)
        if ym:
            try:
                year = int(ym.group(1))
            except ValueError:
                year = None
    if year is None and make and model:
        ym = re.search(rf'{re.escape(model)}\s+(\d{{4}})\b', _cazoo_meta_content(html, 'description') or '', re.I)
        if ym:
            try:
                year = int(ym.group(1))
            except ValueError:
                year = None

    derivative = None
    if title:
        dm = re.match(r'^\d{4}\s*\(\d{2}\)\s+(.*)$', title)
        derivative = dm.group(1).strip() if dm else None

    offers = (product_ld or {}).get('offers') or {}
    price_amount = offers.get('price')
    if price_amount is None:
        price_amount = _cazoo_embedded_value(html, 'vehiclePrice')
    try:
        price_amount = float(price_amount) if price_amount is not None else None
    except (TypeError, ValueError):
        price_amount = None
    price = f'£{int(price_amount):,}' if price_amount is not None else None

    meta_desc = _cazoo_meta_content(html, 'description') or ''
    mileage_amount = _coerce_int(_cazoo_embedded_value(html, 'vehicleMileage'))
    if mileage_amount is None:
        mm = re.search(r'Mileage\s*-\s*([\d,]+)\s*Miles?', meta_desc, re.I)
        if mm:
            mileage_amount = _parse_mileage_amount(mm.group(1))
    mileage = f'{mileage_amount:,} miles' if mileage_amount is not None else None

    fuel_type = _cazoo_embedded_value(html, 'fuel')
    if not fuel_type:
        fm = re.search(r'Hybrid[^,]*|Petrol[^,]*|Diesel[^,]*|Electric[^,]*', meta_desc, re.I)
        fuel_type = fm.group(0).strip() if fm else None

    transmission = _cazoo_embedded_value(html, 'transmission')
    if not transmission:
        tm = re.search(r'(Automatic|Manual)\b', meta_desc, re.I)
        transmission = tm.group(1) if tm else None

    body_type = _cazoo_embedded_value(html, 'body')
    registration = _cazoo_embedded_value(html, 'registration')

    seller_name = None
    seller_location = None
    seller = offers.get('seller') or {}
    if isinstance(seller, dict):
        seller_name = (seller.get('name') or '').strip() or None
        address = seller.get('address') or {}
        if isinstance(address, dict):
            seller_location = (address.get('addressLocality') or '').strip() or None
    if not seller_location and meta_desc:
        lm = re.search(r'for sale in\s+([A-Za-z\s-]+)\.', meta_desc, re.I)
        if lm:
            seller_location = lm.group(1).strip()

    owners = None
    description = (product_ld or {}).get('description') or ''
    om = re.search(r'(\d+)\s+Previous Owners?', description, re.I)
    if om:
        owners = om.group(1)

    image_url = None
    og_match = re.search(r'property="og:image"\s+content="([^"]+)"', html, re.I)
    if not og_match:
        og_match = re.search(r'name="image"\s+property="og:image"\s+content="([^"]+)"', html, re.I)
    if og_match:
        image_url = og_match.group(1).strip() or None

    return {
        'link': clean_url,
        'advert_id': listing_id,
        'title': title,
        'derivative': derivative,
        'make': make,
        'model': model,
        'year': year,
        'price': price,
        'price_amount': price_amount,
        'mileage': mileage,
        'mileage_amount': mileage_amount,
        'fuel_type': fuel_type,
        'body_type': body_type,
        'transmission': transmission,
        'registration': registration,
        'owners': owners,
        'seller_name': seller_name,
        'seller_location': seller_location,
        'image_url': image_url,
        'website_name': 'Cazoo',
    }


def _autotrader_spec_value(specs, spec_key):
    if not isinstance(specs, list):
        return None
    key_upper = (spec_key or '').upper()
    for item in specs:
        if isinstance(item, dict) and (item.get('specKey') or '').upper() == key_upper:
            val = (item.get('value') or '').strip()
            return val or None
    return None


def _autotrader_overview_value(html, label):
    if not html or not label:
        return None
    m = re.search(
        rf'>{re.escape(label)}</p><p[^>]*>(?:<button[^>]*>)?([^<]+)',
        html,
        re.I,
    )
    return m.group(1).strip() if m else None


def _fetch_autotrader_car_from_html(html, url, advert_id):
    """Parse Autotrader car-details HTML when the product-page API is unavailable."""
    clean_url = url.split('?')[0] if '?' in url else url
    h1_match = re.search(r'<h1[^>]*>([^<]+)</h1>', html, re.I)
    title = h1_match.group(1).strip() if h1_match else None

    derivative = None
    if h1_match:
        after_h1 = html[h1_match.end():h1_match.end() + 600]
        deriv_match = re.search(r'<span[^>]*>([^<]+)</span>', after_h1, re.I)
        derivative = deriv_match.group(1).strip() if deriv_match else None

    price = None
    price_amount = None
    price_match = re.search(r'data-testid="advert-price"[^>]*>([^<]+)<', html, re.I)
    if price_match:
        price = price_match.group(1).strip()
        pm = re.search(r'([\d,]+)', price)
        if pm:
            try:
                price_amount = int(pm.group(1).replace(',', ''))
            except ValueError:
                price_amount = None

    mileage = _autotrader_overview_value(html, 'Mileage')
    mileage_amount = _parse_mileage_amount(mileage)

    seller_name = None
    seller_match = re.search(r'>From\s+([^<]+)</p>', html, re.I)
    if seller_match:
        seller_name = seller_match.group(1).strip() or None

    seller_location = None
    loc_match = re.search(
        r'>From\s+[^<]+</p>\s*<div[^>]*>\s*<span[^>]*>([^<]+)</span>',
        html,
        re.I | re.S,
    )
    if loc_match:
        seller_location = loc_match.group(1).strip() or None
    if not seller_location:
        title_tag = re.search(r'<title[^>]*>([^<]+)</title>', html, re.I)
        if title_tag:
            loc_in_title = re.search(r'\bin\s+([A-Z][A-Z\s,]+)\s*$', title_tag.group(1).strip())
            if loc_in_title:
                seller_location = loc_in_title.group(1).strip(' ,').title()

    image_url = None
    img_match = re.search(r'property="og:image"\s+content="([^"]+)"', html, re.I)
    if img_match:
        image_url = img_match.group(1).strip() or None

    year = None
    make = None
    model = None
    if title:
        ym = re.match(r'^(\d{4})\s+(.+)$', title.strip())
        if ym:
            try:
                year = int(ym.group(1))
            except ValueError:
                year = None
            remainder = ym.group(2).strip()
            parts = remainder.split(None, 1)
            if parts:
                make = parts[0]
                model = parts[1] if len(parts) > 1 else None

    return {
        'link': clean_url,
        'advert_id': advert_id,
        'title': title,
        'derivative': derivative,
        'make': make,
        'model': model,
        'year': year,
        'price': price,
        'price_amount': price_amount,
        'mileage': mileage,
        'mileage_amount': mileage_amount,
        'fuel_type': _autotrader_overview_value(html, 'Fuel type'),
        'body_type': _autotrader_overview_value(html, 'Body type'),
        'transmission': _autotrader_overview_value(html, 'Gearbox'),
        'colour': _autotrader_overview_value(html, 'Body colour'),
        'engine': _autotrader_overview_value(html, 'Engine'),
        'registration': _autotrader_overview_value(html, 'Registration'),
        'seller_name': seller_name,
        'seller_location': seller_location,
        'image_url': image_url,
        'website_name': 'Autotrader',
    }


def _fetch_autotrader_car(url):
    """Fetch car listing details from Autotrader product-page API or HTML fallback."""
    advert_id = _autotrader_advert_id_from_url(url)
    if not advert_id:
        return None
    clean_url = url.split('?')[0] if '?' in url else url
    api_url = f'https://www.autotrader.co.uk/product-page/v1/advert/{advert_id}?channel=cars'
    headers = {
        'User-Agent': _CAR_LISTING_HEADERS['User-Agent'],
        'Accept': 'application/json',
    }
    try:
        r = requests.get(api_url, headers=headers, timeout=18)
        if r.status_code == 200:
            data = r.json()
        else:
            data = None
    except Exception as e:
        app.logger.warning(f'Autotrader API fetch failed for {advert_id}: {e}')
        data = None

    if isinstance(data, dict) and data.get('heading'):
        heading = data.get('heading') or {}
        title = (heading.get('title') or '').strip() or None
        derivative = (heading.get('subTitle') or '').strip() or None
        price_block = heading.get('priceBreakdown') or {}
        price_obj = price_block.get('price') if isinstance(price_block.get('price'), dict) else {}
        price_amount = price_obj.get('price')
        price = price_obj.get('priceFormatted') or (f'£{int(price_amount):,}' if price_amount else None)
        if not price and (data.get('gallery') or {}).get('price'):
            price = data['gallery']['price']
        specs = data.get('keySpecification') or (data.get('overview') or {}).get('keySpecification') or []
        ctx = (data.get('advertTrackingData') or {}).get('advertContext') or {}
        vehicle_ctx = (data.get('advertTrackingData') or {}).get('vehicleContext') or {}
        nav = (data.get('navigation') or {}).get('backToSearch') or {}
        mileage = _autotrader_spec_value(specs, 'MILEAGE')
        mileage_amount = ctx.get('mileage')
        if mileage_amount is None and mileage:
            mileage_amount = _parse_mileage_amount(mileage)
        gallery = data.get('gallery') or {}
        image_url = None
        images = gallery.get('images') or []
        if images and isinstance(images[0], dict):
            raw_img = (images[0].get('url') or '').strip()
            if raw_img:
                image_url = raw_img.replace('{resize}', 'w800')
        contact = data.get('contactDetails') or {}
        seller_name = (contact.get('advertiserName') or (data.get('seller') or {}).get('name') or '').strip() or None
        seller_location = ', '.join(
            p for p in [
                (contact.get('advertiserTown') or '').strip(),
                (contact.get('advertiserCounty') or '').strip(),
            ] if p
        ) or None
        return {
            'link': clean_url,
            'advert_id': advert_id,
            'title': title,
            'derivative': derivative,
            'make': (nav.get('make') or ctx.get('make') or '').strip() or None,
            'model': (nav.get('model') or ctx.get('model') or '').strip() or None,
            'year': ctx.get('year'),
            'price': price,
            'price_amount': price_amount,
            'mileage': mileage,
            'mileage_amount': mileage_amount,
            'fuel_type': _autotrader_spec_value(specs, 'FUELTYPE') or (nav.get('fuel') or '').strip() or None,
            'body_type': _autotrader_spec_value(specs, 'BODYTYPE') or (vehicle_ctx.get('bodyType') or '').strip() or None,
            'transmission': _autotrader_spec_value(specs, 'GEARBOX') or (vehicle_ctx.get('transmission') or '').strip() or None,
            'colour': _autotrader_spec_value(specs, 'BODYCOLOUR') or (vehicle_ctx.get('colour') or '').strip() or None,
            'engine': _autotrader_spec_value(specs, 'ENGINESIZELITRES'),
            'owners': _autotrader_spec_value(specs, 'OWNERS'),
            'registration': _autotrader_spec_value(specs, 'REGISTRATION'),
            'seller_name': seller_name,
            'seller_location': seller_location,
            'image_url': image_url,
            'website_name': 'Autotrader',
        }

    try:
        r = requests.get(clean_url, headers=_CAR_LISTING_HEADERS, timeout=18)
        r.raise_for_status()
        parsed = _fetch_autotrader_car_from_html(r.text, url, advert_id)
        if parsed.get('title') or parsed.get('price'):
            return parsed
    except Exception as e:
        app.logger.warning(f'Autotrader HTML fetch failed for {advert_id}: {e}')

    return {'link': clean_url, 'advert_id': advert_id, 'website_name': 'Autotrader'}


def _fetch_carwow_car(url):
    """Fetch car listing details from a Carwow deal page."""
    deal_id = _carwow_deal_id_from_url(url)
    if not deal_id:
        return None
    clean_url = f'https://quotes.carwow.co.uk/deals/{deal_id}'
    try:
        r = requests.get(clean_url, headers=_CAR_LISTING_HEADERS, timeout=18)
        r.raise_for_status()
        html = r.text
    except Exception as e:
        app.logger.warning(f'Carwow fetch failed for {deal_id}: {e}')
        return {'link': clean_url, 'advert_id': deal_id, 'website_name': 'Carwow'}

    tracking = None
    for m in re.finditer(r'dataLayer\.push\(\s*(\{.*?\})\s*\)', html, re.S):
        try:
            obj = json.loads(m.group(1))
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(obj, dict) and (obj.get('deal_id') or obj.get('vehicle')):
            tracking = obj
            break

    vehicle = (tracking or {}).get('vehicle') or {}
    deal = (tracking or {}).get('deal') or {}
    make = (vehicle.get('brand_name') or '').strip() or None
    model = (vehicle.get('model_name') or '').strip() or None

    h1_match = re.search(r'<h1[^>]*>(.*?)</h1>', html, re.I | re.S)
    h1_lines = []
    if h1_match:
        h1_lines = [
            re.sub(r'\s+', ' ', line).strip()
            for line in re.sub(r'<[^>]+>', '\n', h1_match.group(1)).split('\n')
            if line.strip()
        ]
    title = h1_lines[0] if h1_lines else None
    derivative = h1_lines[1] if len(h1_lines) > 1 else None
    if not title and make and model:
        title = f'{make} {model}'.strip()

    summary = _parse_html_dt_dd(html)
    year = summary.get('Year')
    try:
        year = int(year) if year else None
    except (TypeError, ValueError):
        year = None
    if year is None and title:
        ym = re.match(r'^(\d{4})\b', title)
        if ym:
            try:
                year = int(ym.group(1))
            except ValueError:
                year = None

    price_amount = deal.get('price')
    if price_amount is None and tracking:
        price_amount = tracking.get('price')
    try:
        price_amount = float(price_amount) if price_amount is not None else None
    except (TypeError, ValueError):
        price_amount = None
    price = f'£{int(price_amount):,}' if price_amount is not None else None

    mileage = summary.get('Mileage')
    mileage_amount = _parse_mileage_amount(mileage)

    fuel_type = summary.get('Fuel') or (vehicle.get('fuel') or '').strip() or None
    if fuel_type:
        fuel_type = fuel_type[0].upper() + fuel_type[1:]

    transmission = summary.get('Transmission') or (vehicle.get('transmission') or '').strip() or None
    if transmission:
        transmission = transmission[0].upper() + transmission[1:]

    body_raw = (vehicle.get('body_type') or '').strip()
    body_type = body_raw[0].upper() + body_raw[1:] if body_raw else None

    registration = summary.get('Registration number')
    colour = summary.get('Colour')
    if colour and _looks_like_uk_registration(colour):
        registration = registration or colour
        colour = None

    seller_name = ((tracking or {}).get('supplier_name') or '').strip() or None
    seller_location = None
    loc_match = re.search(
        r"dealership-info[^>]*>.*?location[^>]*>.*?</svg>\s*<span>([^<]+)</span>",
        html,
        re.I | re.S,
    )
    if loc_match:
        seller_location = loc_match.group(1).strip() or None

    image_url = None
    img_match = re.search(r'(https://[^"\']*imgix\.net/stock-car-custom-images/original/[^"\']+)', html)
    if img_match:
        image_url = img_match.group(1).split()[0].replace('&amp;', '&')
        image_url = re.sub(r'&w=\d+', '&w=1600', image_url)

    return {
        'link': clean_url,
        'advert_id': deal_id,
        'title': title,
        'derivative': derivative,
        'make': make,
        'model': model,
        'year': year,
        'price': price,
        'price_amount': price_amount,
        'mileage': mileage,
        'mileage_amount': mileage_amount,
        'fuel_type': fuel_type,
        'body_type': body_type,
        'transmission': transmission,
        'colour': colour,
        'registration': registration,
        'seller_name': seller_name,
        'seller_location': seller_location,
        'image_url': image_url,
        'website_name': 'Carwow',
    }


def _fetch_cazoo_car(url):
    """Fetch car listing details from a Cazoo listing page."""
    listing_id = _cazoo_listing_id_from_url(url)
    if not listing_id:
        return None
    clean_url = f'https://www.cazoo.co.uk/cars-for-sale/{listing_id}/'
    html = None
    status_code = None
    try:
        r = _cazoo_fetch_html(clean_url)
        status_code = r.status_code
        r.raise_for_status()
        html = r.text
    except Exception as e:
        app.logger.warning(f'Cazoo fetch failed for {listing_id}: {e}')

    if _cazoo_page_is_blocked(html, status_code):
        app.logger.warning(f'Cazoo page blocked or empty for {listing_id} (status={status_code})')
        return None

    parsed = _parse_cazoo_html(html, clean_url, listing_id)
    return parsed if _car_preview_is_usable(parsed) else None


def _fetch_car_preview(url):
    """Fetch car listing fields from a supported listing URL."""
    url_lower = url.lower()
    if 'autotrader.co.uk' in url_lower:
        return _fetch_autotrader_car(url)
    if 'carwow.co.uk' in url_lower:
        return _fetch_carwow_car(url)
    if 'cazoo.co.uk' in url_lower:
        return _fetch_cazoo_car(url)
    return None


@app.route('/api/cars/preview')
def car_preview():
    """GET ?url=... — fetch car listing fields from Autotrader, Carwow, or Cazoo."""
    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url is required'}), 400
    if not url.startswith(('http://', 'https://')):
        return jsonify({'error': 'Invalid URL'}), 400
    url_lower = url.lower()
    supported = ('autotrader.co.uk', 'carwow.co.uk', 'cazoo.co.uk')
    if not any(host in url_lower for host in supported):
        return jsonify({'error': 'Supported sites: Autotrader, Carwow, and Cazoo UK listing links'}), 400
    data = _fetch_car_preview(url)
    if not data or not _car_preview_is_usable(data):
        host = urlparse(url).netloc.lower()
        if 'cazoo.co.uk' in host:
            return jsonify({
                'error': 'Could not load Cazoo listing (their site often blocks server requests). Try make serve locally, or enter details manually.',
            }), 400
        return jsonify({'error': 'Could not parse listing URL'}), 400
    return jsonify(data), 200


@app.route('/api/cars', methods=['GET'], strict_slashes=False)
def get_cars():
    """List cars from ha_cars. Optional query: status=."""
    if not supabase:
        return jsonify([]), 200
    try:
        query = supabase.table('ha_cars').select('*').order('created_at', desc=True)
        status = (request.args.get('status') or '').strip()
        if status:
            query = query.eq('status', status)
        r = query.execute()
        return jsonify(r.data or []), 200
    except Exception as e:
        app.logger.error(f'Error fetching cars: {e}')
        return jsonify([]), 200


@app.route('/api/cars', methods=['POST'], strict_slashes=False)
def create_car():
    """Create a car row in ha_cars."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        link = (data.get('link') or '').strip()
        if not link:
            return jsonify({'error': 'Link is required'}), 400
        payload = {
            'link': link,
            'advert_id': (data.get('advert_id') or _autotrader_advert_id_from_url(link) or '').strip() or None,
            'title': (data.get('title') or '').strip() or None,
            'derivative': (data.get('derivative') or '').strip() or None,
            'make': (data.get('make') or '').strip() or None,
            'model': (data.get('model') or '').strip() or None,
            'year': data.get('year') if data.get('year') not in (None, '') else None,
            'price': (data.get('price') or '').strip() or None,
            'price_amount': data.get('price_amount'),
            'mileage': (data.get('mileage') or '').strip() or None,
            'mileage_amount': data.get('mileage_amount'),
            'fuel_type': (data.get('fuel_type') or '').strip() or None,
            'body_type': (data.get('body_type') or '').strip() or None,
            'transmission': (data.get('transmission') or '').strip() or None,
            'colour': (data.get('colour') or '').strip() or None,
            'engine': (data.get('engine') or '').strip() or None,
            'owners': (data.get('owners') or '').strip() or None,
            'registration': (data.get('registration') or '').strip() or None,
            'seller_name': (data.get('seller_name') or '').strip() or None,
            'seller_location': (data.get('seller_location') or '').strip() or None,
            'image_url': (data.get('image_url') or '').strip() or None,
            'status': (data.get('status') or 'Considering').strip() or 'Considering',
            'notes': (data.get('notes') or '').strip() or None,
            'model_id': data.get('model_id') if data.get('model_id') not in (None, '') else None,
        }
        r = supabase.table('ha_cars').insert(payload).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f'Error creating car: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/cars/<int:car_id>', methods=['PATCH'])
def update_car(car_id):
    """Update a car listing."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        update_data = {}
        fields = (
            'link', 'advert_id', 'title', 'derivative', 'make', 'model', 'year',
            'price', 'price_amount', 'mileage', 'mileage_amount', 'fuel_type', 'body_type',
            'transmission', 'colour', 'engine', 'owners', 'registration',
            'seller_name', 'seller_location', 'image_url', 'status', 'notes', 'model_id',
        )
        for field in fields:
            if field in data:
                val = data[field]
                if field in ('year', 'mileage_amount', 'model_id'):
                    update_data[field] = val if val not in (None, '') else None
                elif field == 'price_amount':
                    update_data[field] = val
                else:
                    update_data[field] = (val or '').strip() if isinstance(val, str) else val
                    if isinstance(val, str) and field != 'status' and not (val or '').strip():
                        update_data[field] = None
        if 'status' in data:
            update_data['status'] = (data.get('status') or 'Considering').strip() or 'Considering'
        if not update_data:
            return jsonify({'error': 'No fields to update'}), 400
        r = supabase.table('ha_cars').update(update_data).eq('id', car_id).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else update_data), 200
    except Exception as e:
        app.logger.error(f'Error updating car: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/cars/<int:car_id>', methods=['DELETE'])
def delete_car(car_id):
    """Delete a car listing."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_cars').delete().eq('id', car_id).execute()
        return '', 204
    except Exception as e:
        app.logger.error(f'Error deleting car: {e}')
        return jsonify({'error': str(e)}), 500


CAR_BODY_TYPES = (
    'SUV', 'Estate', 'MPV', 'Hatchback', 'Saloon', 'Coupe', 'Convertible', 'Pickup',
)

CAR_MODEL_STATUSES = ('researching', 'shortlist', 'rejected')

_CAR_MODEL_STARTER = [
    {
        'make': 'Kia', 'model': 'Sportage', 'body_type': 'SUV', 'fuel_type': 'Hybrid',
        'advantages': 'Strong value, long warranty, practical boot, good safety kit. Hybrid option for lower running costs.',
        'target_price_min': 18000, 'target_price_max': 28000, 'year_from': 2020, 'max_mileage': 50000,
    },
    {
        'make': 'Toyota', 'model': 'RAV4', 'body_type': 'SUV', 'fuel_type': 'Hybrid',
        'advantages': 'Reliability reputation, hybrid efficiency, solid resale. Spacious for child seats and buggy.',
        'target_price_min': 22000, 'target_price_max': 32000, 'year_from': 2019, 'max_mileage': 55000,
    },
    {
        'make': 'Skoda', 'model': 'Karoq', 'body_type': 'SUV', 'fuel_type': 'Petrol',
        'advantages': 'Clever cabin storage, straightforward tech, often cheaper than VW Group cousins for similar space.',
        'target_price_min': 16000, 'target_price_max': 24000, 'year_from': 2019, 'max_mileage': 60000,
    },
    {
        'make': 'Hyundai', 'model': 'Tucson', 'body_type': 'SUV', 'fuel_type': 'Hybrid',
        'advantages': 'Comfortable ride, good equipment levels, hybrid variants; competitive against Sportage/Tucson class.',
        'target_price_min': 18000, 'target_price_max': 27000, 'year_from': 2020, 'max_mileage': 50000,
    },
    {
        'make': 'Mazda', 'model': 'CX-5', 'body_type': 'SUV', 'fuel_type': 'Petrol',
        'advantages': 'Sharp to drive, upscale interior feel, reliable petrol engines (no hybrid in many used examples).',
        'target_price_min': 17000, 'target_price_max': 26000, 'year_from': 2018, 'max_mileage': 65000,
    },
]


def _car_catalog_entry(make, model, body_type, fuel_type=None, parkers_specs_url=None):
    row = {'make': make, 'model': model, 'body_type': body_type, 'fuel_type': fuel_type}
    if parkers_specs_url:
        row['parkers_specs_url'] = parkers_specs_url
    return row


CAR_MAKE_MODEL_CATALOG = [
    _car_catalog_entry(
        'Kia', 'EV2', 'SUV', 'Electric',
        parkers_specs_url='https://www.parkers.co.uk/kia/ev2/suv-2026/specs/',
    ),
    _car_catalog_entry('Kia', 'Sportage', 'SUV', 'Hybrid'),
    _car_catalog_entry('Kia', 'Niro', 'SUV', 'Hybrid'),
    _car_catalog_entry('Kia', 'Sorento', 'SUV', 'Hybrid'),
    _car_catalog_entry('Kia', 'Ceed', 'Hatchback', 'Petrol'),
    _car_catalog_entry('Kia', 'Ceed Sportswagon', 'Estate', 'Petrol'),
    _car_catalog_entry('Toyota', 'RAV4', 'SUV', 'Hybrid'),
    _car_catalog_entry('Toyota', 'Corolla Cross', 'SUV', 'Hybrid'),
    _car_catalog_entry('Toyota', 'C-HR', 'SUV', 'Hybrid'),
    _car_catalog_entry('Toyota', 'Yaris Cross', 'SUV', 'Hybrid'),
    _car_catalog_entry('Toyota', 'Prius', 'Hatchback', 'Hybrid'),
    _car_catalog_entry('Toyota', 'Corolla', 'Hatchback', 'Hybrid'),
    _car_catalog_entry('Toyota', 'Corolla Touring Sports', 'Estate', 'Hybrid'),
    _car_catalog_entry('Hyundai', 'Tucson', 'SUV', 'Hybrid'),
    _car_catalog_entry('Hyundai', 'Santa Fe', 'SUV', 'Hybrid'),
    _car_catalog_entry('Hyundai', 'Kona', 'SUV', 'Electric'),
    _car_catalog_entry('Hyundai', 'i30', 'Hatchback', 'Petrol'),
    _car_catalog_entry('Hyundai', 'i30 Tourer', 'Estate', 'Petrol'),
    _car_catalog_entry('Skoda', 'Karoq', 'SUV', 'Petrol'),
    _car_catalog_entry('Skoda', 'Kodiaq', 'SUV', 'Petrol'),
    _car_catalog_entry('Skoda', 'Octavia', 'Estate', 'Petrol'),
    _car_catalog_entry('Skoda', 'Octavia', 'Hatchback', 'Petrol'),
    _car_catalog_entry('Skoda', 'Superb Estate', 'Estate', 'Petrol'),
    _car_catalog_entry('Skoda', 'Enyaq', 'SUV', 'Electric'),
    _car_catalog_entry('Volkswagen', 'Tiguan', 'SUV', 'Petrol'),
    _car_catalog_entry('Volkswagen', 'T-Roc', 'SUV', 'Petrol'),
    _car_catalog_entry('Volkswagen', 'Golf', 'Hatchback', 'Petrol'),
    _car_catalog_entry('Volkswagen', 'Golf Estate', 'Estate', 'Petrol'),
    _car_catalog_entry('Volkswagen', 'ID.4', 'SUV', 'Electric'),
    _car_catalog_entry('Volkswagen', 'Touran', 'MPV', 'Petrol'),
    _car_catalog_entry('Volkswagen', 'Sharan', 'MPV', 'Diesel'),
    _car_catalog_entry('Mazda', 'CX-5', 'SUV', 'Petrol'),
    _car_catalog_entry('Mazda', 'CX-30', 'SUV', 'Petrol'),
    _car_catalog_entry('Mazda', 'CX-60', 'SUV', 'Hybrid'),
    _car_catalog_entry('Mazda', 'Mazda3', 'Hatchback', 'Petrol'),
    _car_catalog_entry('Honda', 'CR-V', 'SUV', 'Hybrid'),
    _car_catalog_entry('Honda', 'HR-V', 'SUV', 'Hybrid'),
    _car_catalog_entry('Honda', 'Jazz', 'Hatchback', 'Hybrid'),
    _car_catalog_entry('Honda', 'Civic', 'Hatchback', 'Hybrid'),
    _car_catalog_entry('Nissan', 'Qashqai', 'SUV', 'Hybrid'),
    _car_catalog_entry('Nissan', 'X-Trail', 'SUV', 'Hybrid'),
    _car_catalog_entry('Nissan', 'Leaf', 'Hatchback', 'Electric'),
    _car_catalog_entry('Nissan', 'Ariya', 'SUV', 'Electric'),
    _car_catalog_entry('Ford', 'Kuga', 'SUV', 'Hybrid'),
    _car_catalog_entry('Ford', 'Puma', 'SUV', 'Petrol'),
    _car_catalog_entry('Ford', 'Focus Estate', 'Estate', 'Petrol'),
    _car_catalog_entry('Ford', 'S-Max', 'MPV', 'Petrol'),
    _car_catalog_entry('Ford', 'Galaxy', 'MPV', 'Diesel'),
    _car_catalog_entry('BMW', 'X1', 'SUV', 'Petrol'),
    _car_catalog_entry('BMW', 'X3', 'SUV', 'Petrol'),
    _car_catalog_entry('BMW', '3 Series Touring', 'Estate', 'Petrol'),
    _car_catalog_entry('BMW', 'iX1', 'SUV', 'Electric'),
    _car_catalog_entry('Mercedes-Benz', 'GLA', 'SUV', 'Petrol'),
    _car_catalog_entry('Mercedes-Benz', 'GLB', 'SUV', 'Petrol'),
    _car_catalog_entry('Mercedes-Benz', 'GLC', 'SUV', 'Petrol'),
    _car_catalog_entry('Mercedes-Benz', 'B-Class', 'MPV', 'Petrol'),
    _car_catalog_entry('Mercedes-Benz', 'C-Class Estate', 'Estate', 'Petrol'),
    _car_catalog_entry('Audi', 'Q3', 'SUV', 'Petrol'),
    _car_catalog_entry('Audi', 'Q5', 'SUV', 'Petrol'),
    _car_catalog_entry('Audi', 'A4 Avant', 'Estate', 'Petrol'),
    _car_catalog_entry('Audi', 'Q4 e-tron', 'SUV', 'Electric'),
    _car_catalog_entry('Volvo', 'XC40', 'SUV', 'Hybrid'),
    _car_catalog_entry('Volvo', 'XC60', 'SUV', 'Hybrid'),
    _car_catalog_entry('Volvo', 'XC90', 'SUV', 'Hybrid'),
    _car_catalog_entry('Volvo', 'V60', 'Estate', 'Hybrid'),
    _car_catalog_entry('Volvo', 'V90', 'Estate', 'Hybrid'),
    _car_catalog_entry('Peugeot', '3008', 'SUV', 'Hybrid'),
    _car_catalog_entry('Peugeot', '5008', 'SUV', 'Petrol'),
    _car_catalog_entry('Peugeot', '308', 'Hatchback', 'Petrol'),
    _car_catalog_entry('Peugeot', '308 SW', 'Estate', 'Petrol'),
    _car_catalog_entry('Renault', 'Captur', 'SUV', 'Hybrid'),
    _car_catalog_entry('Renault', 'Austral', 'SUV', 'Hybrid'),
    _car_catalog_entry('Renault', 'Scenic E-Tech', 'SUV', 'Electric'),
    _car_catalog_entry('Renault', 'Grand Scenic', 'MPV', 'Diesel'),
    _car_catalog_entry('Citroen', 'C4', 'SUV', 'Petrol'),
    _car_catalog_entry('Citroen', 'C5 Aircross', 'SUV', 'Hybrid'),
    _car_catalog_entry('Citroen', 'Berlingo', 'MPV', 'Petrol'),
    _car_catalog_entry('Citroen', 'Spacetourer', 'MPV', 'Diesel'),
    _car_catalog_entry('Seat', 'Ateca', 'SUV', 'Petrol'),
    _car_catalog_entry('Seat', 'Leon Estate', 'Estate', 'Petrol'),
    _car_catalog_entry('Cupra', 'Formentor', 'SUV', 'Hybrid'),
    _car_catalog_entry('Cupra', 'Born', 'Hatchback', 'Electric'),
    _car_catalog_entry('Dacia', 'Duster', 'SUV', 'Petrol'),
    _car_catalog_entry('Dacia', 'Jogger', 'Estate', 'Hybrid'),
    _car_catalog_entry('Mini', 'Countryman', 'SUV', 'Petrol'),
    _car_catalog_entry('Mini', 'Electric Cooper', 'Hatchback', 'Electric'),
    _car_catalog_entry('Land Rover', 'Discovery Sport', 'SUV', 'Diesel'),
    _car_catalog_entry('Land Rover', 'Range Rover Evoque', 'SUV', 'Hybrid'),
    _car_catalog_entry('Land Rover', 'Defender 110', 'SUV', 'Diesel'),
    _car_catalog_entry('Jeep', 'Compass', 'SUV', 'Hybrid'),
    _car_catalog_entry('Jeep', 'Avenger', 'SUV', 'Electric'),
    _car_catalog_entry('Subaru', 'Forester', 'SUV', 'Hybrid'),
    _car_catalog_entry('Subaru', 'Outback', 'Estate', 'Petrol'),
    _car_catalog_entry('Lexus', 'NX', 'SUV', 'Hybrid'),
    _car_catalog_entry('Lexus', 'RX', 'SUV', 'Hybrid'),
    _car_catalog_entry('Tesla', 'Model 3', 'Saloon', 'Electric'),
    _car_catalog_entry('Tesla', 'Model Y', 'SUV', 'Electric'),
    _car_catalog_entry('MG', 'ZS', 'SUV', 'Electric'),
    _car_catalog_entry('MG', 'HS', 'SUV', 'Hybrid'),
]


def _search_car_catalog(query, body_type=None, limit=25):
    q = (query or '').strip().lower()
    words = [w for w in re.split(r'\s+', q) if w]
    limit = max(1, min(int(limit or 25), 50))
    body = (body_type or '').strip()
    results = []
    for item in CAR_MAKE_MODEL_CATALOG:
        if body and item.get('body_type') != body:
            continue
        hay = ' '.join(
            str(item.get(k) or '')
            for k in ('make', 'model', 'body_type', 'fuel_type')
        ).lower()
        if words and not all(w in hay for w in words):
            continue
        row = dict(item)
        row['label'] = f"{item['make']} {item['model']}"
        if row.get('parkers_specs_url'):
            row['review_link'] = row['parkers_specs_url']
        results.append(row)
        if len(results) >= limit:
            break
    if not results and len(words) == 1 and len(words[0]) >= 2:
        needle = words[0]
        for item in CAR_MAKE_MODEL_CATALOG:
            if body and item.get('body_type') != body:
                continue
            hay = f"{item.get('make', '')} {item.get('model', '')}".lower()
            if needle not in hay:
                continue
            row = dict(item)
            row['label'] = f"{item['make']} {item['model']}"
            if row.get('parkers_specs_url'):
                row['review_link'] = row['parkers_specs_url']
            results.append(row)
            if len(results) >= limit:
                break
    return results


def _slugify_car_segment(value):
    return re.sub(r'[^a-z0-9]+', '-', (value or '').strip().lower()).strip('-')


def _parkers_make_model_slug(value):
    """Parkers URLs use lowercase hyphenated slugs (e.g. kia, sportage, ev2)."""
    return re.sub(r'[^a-z0-9]+', '', (value or '').strip().lower())


def _parkers_specs_url(make, model):
    make_s = _slugify_car_segment(make)
    model_s = _slugify_car_segment(model) or _parkers_make_model_slug(model)
    if not make_s or not model_s:
        return None
    return f'https://www.parkers.co.uk/{make_s}/{model_s}/specs/'


def _normalize_catalog_model_token(token):
    t = (token or '').strip()
    if not t:
        return t
    if re.match(r'^ev\d+$', t, re.I):
        return t.upper()
    if re.match(r'^[a-z]\d', t, re.I):
        return t.upper()
    if '-' in t and len(t) <= 8:
        return '-'.join(p.upper() if len(p) <= 2 else p.title() for p in t.split('-'))
    return t.title()


def _catalog_guess_from_query(query):
    """When the static catalog misses, build make + model from typed text (e.g. Kia EV2)."""
    q = (query or '').strip()
    if len(q) < 3:
        return None
    parts = re.split(r'\s+', q, maxsplit=1)
    if len(parts) < 2:
        return None
    make = parts[0].strip().title()
    if make.lower() in ('mercedes', 'mercedes benz'):
        make = 'Mercedes-Benz'
    model = ' '.join(_normalize_catalog_model_token(w) for w in parts[1].split())
    if not make or not model:
        return None
    parkers = _parkers_specs_url(make, model)
    return {
        'make': make,
        'model': model,
        'body_type': None,
        'fuel_type': None,
        'label': f'{make} {model}',
        'guessed': True,
        'parkers_specs_url': parkers,
        'review_link': parkers,
    }


def _is_parkers_url(url):
    return 'parkers.co.uk' in (url or '').lower()


def _normalize_parkers_specs_url(url):
    clean = (url or '').split('#')[0].strip()
    if not clean:
        return None
    if not clean.startswith(('http://', 'https://')):
        clean = 'https://' + clean.lstrip('/')
    parsed = urlparse(clean)
    if not _is_parkers_url(clean):
        return clean
    path = (parsed.path or '').rstrip('/')
    if not path.endswith('/specs'):
        path = path + '/specs'
    return urlunparse((parsed.scheme, parsed.netloc, path + '/', '', '', ''))


def _parse_parkers_spec_highlights(html):
    labels = re.findall(
        r'class="specs-result-item__detail-list__item__label[^"]*">([^<]+)</span>',
        html or '',
        re.I,
    )
    values = re.findall(
        r'class="specs-result-item__detail-list__item__value">([^<]+)',
        html or '',
        re.I,
    )
    labels = [re.sub(r'\s+', ' ', unescape(l)).strip().lower() for l in labels]
    values = [re.sub(r'\s+', ' ', unescape(v)).strip() for v in values]
    engines = set()
    range_miles = []
    mpg_vals = []
    consumption = set()
    pair_count = min(len(labels), len(values))
    for i in range(pair_count):
        lab = labels[i]
        val = values[i]
        if lab == 'engine type':
            engines.add(val)
        elif lab == 'electric range':
            rm = re.search(r'(\d+)\s*miles', val, re.I)
            if rm:
                range_miles.append(int(rm.group(1)))
        elif 'mpg' in val.lower() or 'mpg' in lab:
            mpg_m = re.search(r'([\d.]+)\s*mpg', val, re.I)
            if mpg_m:
                mpg_vals.append(float(mpg_m.group(1)))
        elif 'consumption' in lab or 'mpg' in lab:
            mpg_m = re.search(r'([\d.]+)\s*mpg', val, re.I)
            if mpg_m:
                mpg_vals.append(float(mpg_m.group(1)))
            elif val:
                consumption.add(val)

    engine_list = sorted(engines)
    if engine_list:
        engine_summary = ' · '.join(engine_list[:3])
        if len(engine_list) > 3:
            engine_summary += f' (+{len(engine_list) - 3} more)'
    else:
        engine_summary = None

    range_summary = None
    if range_miles:
        best = max(range_miles)
        range_summary = f'Up to {best} miles (electric)'
    elif mpg_vals:
        range_summary = f'Up to {max(mpg_vals):.1f} mpg (best on Parkers page)'
    elif consumption:
        range_summary = next(iter(consumption))

    highlight_lines = []
    if engine_summary:
        highlight_lines.append(f'Engine: {engine_summary}')
    if range_summary:
        highlight_lines.append(f'Range / economy: {range_summary}')
    specs_highlights = '\n'.join(highlight_lines) if highlight_lines else None
    return engine_summary, range_summary, specs_highlights


def _parse_parkers_specs_html(html, url):
    clean_url = _normalize_parkers_specs_url(url)
    fuel_type = None
    make = None
    model = None
    vehicle_name = None
    fm = re.search(r'"fuelType"\s*:\s*"([^"]+)"', html or '', re.I)
    if fm:
        fuel_type = fm.group(1).replace('NotSet', '').strip() or None
    make_m = re.search(r'"makeName"\s*:\s*"([^"]+)"', html or '', re.I)
    if make_m:
        make = make_m.group(1).strip()
    range_m = re.search(r'"rangeName"\s*:\s*"([^"]+)"', html or '', re.I)
    if range_m:
        model = range_m.group(1).strip()
    vn = re.search(r'"vehicleName"\s*:\s*"([^"]+)"', html or '', re.I)
    if vn:
        vehicle_name = vn.group(1).strip()
    body_style = None
    bs = re.search(r'"bodyStyle"\s*:\s*"([^"]+)"', html or '', re.I)
    if bs:
        body_style = bs.group(1).strip()
    if not make or not model:
        title_m = re.search(r'<title>([^<]+)</title>', html or '', re.I)
        if title_m:
            title = unescape(title_m.group(1))
            tm = re.match(r'^(.+?)\s+specs\s*&', title, re.I)
            if tm and not vehicle_name:
                vehicle_name = tm.group(1).strip()

    engine_summary, range_summary, specs_highlights = _parse_parkers_spec_highlights(html)

    if fuel_type:
        fuel_type = fuel_type.title()
        if fuel_type.lower() == 'electric':
            fuel_type = 'Electric'

    return {
        'link': clean_url,
        'make': make,
        'model': model,
        'vehicle_name': vehicle_name,
        'fuel_type': fuel_type,
        'body_style': body_style,
        'engine_summary': engine_summary,
        'range_summary': range_summary,
        'specs_highlights': specs_highlights,
        'website_name': 'Parkers',
    }


def _fetch_parkers_specs(url):
    clean_url = _normalize_parkers_specs_url(url)
    if not clean_url or not _is_parkers_url(clean_url):
        return None
    try:
        r = requests.get(clean_url, headers=_CAR_LISTING_HEADERS, timeout=22)
        r.raise_for_status()
        parsed = _parse_parkers_specs_html(r.text, clean_url)
        if parsed.get('engine_summary') or parsed.get('range_summary') or parsed.get('fuel_type'):
            return parsed
        if parsed.get('vehicle_name') or parsed.get('make'):
            return parsed
    except Exception as e:
        app.logger.warning(f'Parkers fetch failed for {clean_url}: {e}')
    return None


def _apply_parkers_fields_to_model_payload(payload, parkers):
    if not parkers:
        return payload
    for key in ('engine_summary', 'range_summary', 'specs_highlights'):
        if parkers.get(key):
            payload[key] = parkers[key]
    if parkers.get('fuel_type') and not payload.get('fuel_type'):
        payload['fuel_type'] = parkers['fuel_type']
    if parkers.get('link'):
        payload['review_link'] = parkers['link']
    payload['specs_fetched_at'] = datetime.now(timezone.utc).isoformat()
    return payload


def _autotrader_model_page_url(make, model):
    make_s = _slugify_car_segment(make)
    model_s = _slugify_car_segment(model)
    if not make_s or not model_s:
        return None
    return f'https://www.autotrader.co.uk/cars/new/{make_s}/{model_s}'


def _autotrader_review_search_url(make, model):
    q = f'{make} {model} review'.strip()
    return f'https://www.autotrader.co.uk/content/car-reviews?q={quote(q)}'


def _build_autotrader_search_url(
    make,
    model,
    postcode=None,
    price_from=None,
    price_to=None,
    year_from=None,
    year_to=None,
    max_mileage=None,
    fuel_type=None,
    body_type=None,
    page=1,
):
    params = [
        ('channel', 'cars'),
        ('advertising-location', 'at_cars'),
        ('include-delivery-option', 'on'),
        ('sort', 'price-asc'),
        ('make', (make or '').strip()),
        ('model', (model or '').strip()),
    ]
    pc = (postcode or os.getenv('CAR_SEARCH_POSTCODE') or '').strip().replace(' ', '')
    if pc:
        params.append(('postcode', pc))
        params.append(('radius', '1500'))
    if price_from not in (None, ''):
        params.append(('price-from', str(int(price_from))))
    if price_to not in (None, ''):
        params.append(('price-to', str(int(price_to))))
    if year_from not in (None, ''):
        params.append(('year-from', str(int(year_from))))
    if year_to not in (None, ''):
        params.append(('year-to', str(int(year_to))))
    if max_mileage not in (None, ''):
        params.append(('maximum-mileage', str(int(max_mileage))))
    if (fuel_type or '').strip():
        params.append(('fuel-type', fuel_type.strip().lower().replace(' ', '-')))
    if (body_type or '').strip():
        params.append(('body-type', body_type.strip().lower()))
    if page and int(page) > 1:
        params.append(('page', str(int(page))))
    query = urlencode(params)
    return f'https://www.autotrader.co.uk/car-search?{query}'


def _parse_autotrader_search_html(html):
    """Best-effort parse of search results; Autotrader may block datacentre requests."""
    if not html or _cazoo_page_is_blocked(html):
        return []
    seen_ids = set()
    listings = []

    for m in re.finditer(
        r'https://www\.autotrader\.co\.uk/car-details/(\d+)[^"\'\s<]*',
        html,
        re.I,
    ):
        advert_id = m.group(1)
        if advert_id in seen_ids:
            continue
        seen_ids.add(advert_id)
        link = f'https://www.autotrader.co.uk/car-details/{advert_id}'
        listings.append({
            'advert_id': advert_id,
            'link': link,
            'title': None,
            'price': None,
            'mileage': None,
            'year': None,
        })

    for item in listings:
        aid = item['advert_id']
        ctx_pat = rf'car-details/{aid}[^"]*".{{0,1200}}?£([\d,]+)'
        cm = re.search(ctx_pat, html, re.I | re.S)
        if cm:
            item['price'] = f'£{cm.group(1)}'
        title_m = re.search(
            rf'car-details/{aid}[^>]*>[^<]*<[^>]*>([^<]{{8,80}})</',
            html,
            re.I | re.S,
        )
        if title_m:
            item['title'] = re.sub(r'\s+', ' ', title_m.group(1)).strip()

    for m in re.finditer(
        r'"advertId"\s*:\s*"(\d+)".{0,800}?"title"\s*:\s*"([^"]+)".{0,400}?"price"\s*:\s*"?([^",}]+)',
        html,
        re.I | re.S,
    ):
        advert_id = m.group(1)
        if advert_id in seen_ids:
            continue
        seen_ids.add(advert_id)
        price_raw = m.group(3).strip()
        price = price_raw if price_raw.startswith('£') else (
            f'£{int(float(price_raw)):,}' if price_raw.replace('.', '', 1).isdigit() else price_raw
        )
        listings.append({
            'advert_id': advert_id,
            'link': f'https://www.autotrader.co.uk/car-details/{advert_id}',
            'title': m.group(2).replace('\\u002F', '/'),
            'price': price,
            'mileage': None,
            'year': None,
        })

    return listings[:24]


def _fetch_autotrader_search_listings(make, model, **kwargs):
    search_url = _build_autotrader_search_url(make, model, **kwargs)
    blocked = False
    listings = []
    try:
        r = requests.get(search_url, headers=_CAR_LISTING_HEADERS, timeout=20)
        if r.status_code in (403, 429) or 'Just a moment' in (r.text or ''):
            blocked = True
        else:
            listings = _parse_autotrader_search_html(r.text)
    except Exception as e:
        app.logger.warning(f'Autotrader search fetch failed: {e}')
        blocked = True
    return {
        'search_url': search_url,
        'listings': listings,
        'blocked': blocked,
        'source': 'autotrader',
    }


def _car_model_row_to_json(row):
    row = dict(row)
    make = row.get('make') or ''
    model = row.get('model') or ''
    if not row.get('review_link'):
        row['review_link'] = _parkers_specs_url(make, model)
    row['parkers_default_link'] = _parkers_specs_url(make, model)
    row['review_search_link'] = _autotrader_review_search_url(make, model)
    row['search_url'] = _build_autotrader_search_url(
        make,
        model,
        postcode=row.get('postcode'),
        price_from=row.get('target_price_min'),
        price_to=row.get('target_price_max'),
        year_from=row.get('year_from'),
        year_to=row.get('year_to'),
        max_mileage=row.get('max_mileage'),
        fuel_type=row.get('fuel_type'),
        body_type=row.get('body_type'),
    )
    return row


def _parkers_make_model_from_path(url):
    path = (urlparse(url).path or '').strip('/')
    parts = [p for p in path.split('/') if p and p.lower() != 'specs']
    if not parts:
        return None, None
    make_raw = parts[0].replace('-', ' ')
    make = ' '.join(w.title() for w in make_raw.split())
    if make.lower().replace(' ', '') in ('mercedesbenz',):
        make = 'Mercedes-Benz'
    model = None
    if len(parts) > 1:
        model = _normalize_catalog_model_token(parts[1].replace('-', ' '))
    return make or None, model or None


def _listing_hosts():
    return ('autotrader.co.uk', 'carwow.co.uk', 'cazoo.co.uk')


def _is_car_listing_url(url):
    lower = (url or '').lower()
    return any(host in lower for host in _listing_hosts())


@app.route('/api/cars/from-link', methods=['GET'])
def car_from_link():
    """Classify a pasted URL — Parkers specs (research model) or used listing."""
    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url is required'}), 400
    if not url.startswith(('http://', 'https://')):
        url = 'https://' + url.lstrip('/')

    if _is_parkers_url(url):
        parkers = _fetch_parkers_specs(url)
        if not parkers:
            return jsonify({'error': 'Could not read that Parkers page'}), 400
        make = parkers.get('make')
        model = parkers.get('model')
        if not make or not model:
            path_make, path_model = _parkers_make_model_from_path(url)
            make = make or path_make
            model = model or path_model
        body_type = None
        bstyle = (parkers.get('body_style') or '').lower()
        if bstyle in ('4x4', 'suv'):
            body_type = 'SUV'
        fuel = parkers.get('fuel_type')
        return jsonify({
            'kind': 'parkers_model',
            'make': make,
            'model': model,
            'fuel_type': fuel,
            'body_type': body_type,
            'review_link': parkers.get('link') or _normalize_parkers_specs_url(url),
            'engine_summary': parkers.get('engine_summary'),
            'range_summary': parkers.get('range_summary'),
            'specs_highlights': parkers.get('specs_highlights'),
            'vehicle_name': parkers.get('vehicle_name'),
        }), 200

    if _is_car_listing_url(url):
        listing = _fetch_car_preview(url)
        if not listing or not _car_preview_is_usable(listing):
            return jsonify({'error': 'Could not read that listing — try Autotrader car-details URL'}), 400
        listing['kind'] = 'listing'
        return jsonify(listing), 200

    return jsonify({
        'error': 'Paste a Parkers specs link (parkers.co.uk/…/specs/) or an Autotrader/Carwow listing',
    }), 400


@app.route('/api/car-models/parkers-preview', methods=['GET'])
def car_models_parkers_preview():
    """Fetch engine / range highlights from a Parkers specs URL."""
    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url is required'}), 400
    if not _is_parkers_url(url):
        return jsonify({'error': 'Use a parkers.co.uk specs link (e.g. …/kia/ev2/suv-2026/specs/)'}), 400
    data = _fetch_parkers_specs(url)
    if not data:
        return jsonify({'error': 'Could not read that Parkers page'}), 400
    return jsonify(data), 200


@app.route('/api/car-models/<int:model_id>/fetch-parkers', methods=['POST'])
def car_model_fetch_parkers(model_id):
    """Re-fetch Parkers highlights for a saved model (uses review_link or default URL)."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        r = supabase.table('ha_car_models').select('*').eq('id', model_id).limit(1).execute()
        rows = r.data or []
        if not rows:
            return jsonify({'error': 'Model not found'}), 404
        row = rows[0]
        url = (row.get('review_link') or '').strip() or _parkers_specs_url(row.get('make'), row.get('model'))
        if not url:
            return jsonify({'error': 'No Parkers link — set review_link or make/model'}), 400
        parkers = _fetch_parkers_specs(url)
        if not parkers:
            return jsonify({'error': 'Could not fetch Parkers specs'}), 400
        update = _apply_parkers_fields_to_model_payload({}, parkers)
        supabase.table('ha_car_models').update(update).eq('id', model_id).execute()
        merged = {**row, **update}
        return jsonify(_car_model_row_to_json(merged)), 200
    except Exception as e:
        app.logger.error(f'Parkers fetch for model {model_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/car-models/catalog', methods=['GET'])
def car_models_catalog():
    """Search make / model / body type to add a car to research."""
    q = (request.args.get('q') or request.args.get('query') or '').strip()
    body_type = (request.args.get('body_type') or '').strip()
    try:
        limit = int(request.args.get('limit', 25))
    except ValueError:
        limit = 25
    if not q and not body_type:
        return jsonify({'items': [], 'hint': 'Type a make or model, or pick a body type filter.'})
    items = _search_car_catalog(q, body_type=body_type or None, limit=limit)
    if not items and q:
        guess = _catalog_guess_from_query(q)
        if guess and (not body_type or guess.get('body_type') == body_type):
            items = [guess]
    return jsonify({'items': items, 'count': len(items)})


@app.route('/api/car-models/meta', methods=['GET'])
def car_models_meta():
    return jsonify({
        'body_types': list(CAR_BODY_TYPES),
        'statuses': list(CAR_MODEL_STATUSES),
        'catalog_size': len(CAR_MAKE_MODEL_CATALOG),
        'specs_source': {
            'name': 'Parkers',
            'url': 'https://www.parkers.co.uk/car-specs/',
            'why': 'UK specs hub — engine type, electric range or MPG, dimensions. Paste a Parkers specs URL or use Fetch.',
        },
        'listing_source': {
            'name': 'Autotrader',
            'url': 'https://www.autotrader.co.uk/',
            'why': 'Used stock, prices, and adverts to save. Paste listing links to auto-fill.',
        },
    })


@app.route('/api/car-models', methods=['GET'], strict_slashes=False)
def get_car_models():
    if not supabase:
        return jsonify([]), 200
    try:
        r = supabase.table('ha_car_models').select('*').order('sort_order').order('make').order('model').execute()
        rows = [_car_model_row_to_json(x) for x in (r.data or [])]
        return jsonify(rows), 200
    except Exception as e:
        app.logger.error(f'Error fetching car models: {e}')
        err = str(e)
        if 'Could not find the table' in err and 'ha_car_models' in err:
            return jsonify({'error': 'Run tables/ha_car_models.sql in Supabase', 'code': 'car_models_table_missing'}), 503
        return jsonify([]), 200


@app.route('/api/car-models/starter', methods=['POST'])
def seed_car_model_starter():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        existing = supabase.table('ha_car_models').select('id').limit(1).execute()
        if existing.data:
            return jsonify({'message': 'Models already exist', 'added': 0}), 200
        payload = []
        for i, item in enumerate(_CAR_MODEL_STARTER):
            payload.append({**item, 'sort_order': i, 'status': 'researching'})
        r = supabase.table('ha_car_models').insert(payload).execute()
        rows = [_car_model_row_to_json(x) for x in (r.data or [])]
        return jsonify({'added': len(rows), 'items': rows}), 201
    except Exception as e:
        app.logger.error(f'Error seeding car models: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/car-models', methods=['POST'], strict_slashes=False)
def create_car_model():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    data = request.get_json() or {}
    make = (data.get('make') or '').strip()
    model = (data.get('model') or '').strip()
    if not make or not model:
        return jsonify({'error': 'Make and model are required'}), 400
    status = (data.get('status') or 'researching').strip().lower()
    if status not in CAR_MODEL_STATUSES:
        status = 'researching'
    payload = {
        'make': make,
        'model': model,
        'body_type': (data.get('body_type') or '').strip() or None,
        'fuel_type': (data.get('fuel_type') or '').strip() or None,
        'advantages': (data.get('advantages') or '').strip() or None,
        'concerns': (data.get('concerns') or '').strip() or None,
        'target_price_min': data.get('target_price_min') or None,
        'target_price_max': data.get('target_price_max') or None,
        'year_from': data.get('year_from') or None,
        'year_to': data.get('year_to') or None,
        'max_mileage': data.get('max_mileage') or None,
        'postcode': (data.get('postcode') or '').strip() or None,
        'review_link': (data.get('review_link') or '').strip() or _parkers_specs_url(make, model),
        'status': status,
        'sort_order': data.get('sort_order') if data.get('sort_order') is not None else 0,
        'notes': (data.get('notes') or '').strip() or None,
        'engine_summary': (data.get('engine_summary') or '').strip() or None,
        'range_summary': (data.get('range_summary') or '').strip() or None,
        'specs_highlights': (data.get('specs_highlights') or '').strip() or None,
    }
    if data.get('fetch_parkers'):
        parkers = _fetch_parkers_specs(payload['review_link'])
        if parkers:
            _apply_parkers_fields_to_model_payload(payload, parkers)
    try:
        r = supabase.table('ha_car_models').insert(payload).execute()
        rows = r.data or []
        return jsonify(_car_model_row_to_json(rows[0] if rows else payload)), 201
    except Exception as e:
        app.logger.error(f'Error creating car model: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/car-models/<int:model_id>', methods=['PATCH'])
def update_car_model(model_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    data = request.get_json() or {}
    update_data = {}
    for field in (
        'make', 'model', 'body_type', 'fuel_type', 'advantages', 'concerns',
        'target_price_min', 'target_price_max', 'year_from', 'year_to', 'max_mileage',
        'postcode', 'review_link', 'status', 'sort_order', 'notes',
        'engine_summary', 'range_summary', 'specs_highlights', 'specs_fetched_at',
    ):
        if field not in data:
            continue
        val = data[field]
        if field in ('target_price_min', 'target_price_max', 'year_from', 'year_to', 'max_mileage', 'sort_order'):
            update_data[field] = val if val not in (None, '') else None
        elif field == 'status':
            st = (val or 'researching').strip().lower()
            update_data[field] = st if st in CAR_MODEL_STATUSES else 'researching'
        elif isinstance(val, str):
            update_data[field] = val.strip() or None
        else:
            update_data[field] = val
    if data.get('fetch_parkers'):
        tr = supabase.table('ha_car_models').select('*').eq('id', model_id).limit(1).execute()
        base = (tr.data or [{}])[0]
        url = (update_data.get('review_link') or base.get('review_link') or '').strip()
        if not url:
            url = _parkers_specs_url(base.get('make'), base.get('model'))
        parkers = _fetch_parkers_specs(url) if url else None
        if parkers:
            _apply_parkers_fields_to_model_payload(update_data, parkers)
    if not update_data:
        return jsonify({'error': 'No fields to update'}), 400
    try:
        r = supabase.table('ha_car_models').update(update_data).eq('id', model_id).execute()
        rows = r.data or []
        return jsonify(_car_model_row_to_json(rows[0] if rows else update_data)), 200
    except Exception as e:
        app.logger.error(f'Error updating car model {model_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/car-models/<int:model_id>', methods=['DELETE'])
def delete_car_model(model_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_car_models').delete().eq('id', model_id).execute()
        return '', 204
    except Exception as e:
        app.logger.error(f'Error deleting car model {model_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/car-models/<int:model_id>/search', methods=['GET'])
def car_model_live_search(model_id):
    """Live used stock for a researched model (Autotrader). Falls back to search_url if blocked."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        r = supabase.table('ha_car_models').select('*').eq('id', model_id).limit(1).execute()
        rows = r.data or []
        if not rows:
            return jsonify({'error': 'Model not found'}), 404
        row = _car_model_row_to_json(rows[0])
        result = _fetch_autotrader_search_listings(
            row['make'],
            row['model'],
            postcode=row.get('postcode'),
            price_from=row.get('target_price_min'),
            price_to=row.get('target_price_max'),
            year_from=row.get('year_from'),
            year_to=row.get('year_to'),
            max_mileage=row.get('max_mileage'),
            fuel_type=row.get('fuel_type'),
            body_type=row.get('body_type'),
        )
        enriched = []
        for listing in result.get('listings') or []:
            if listing.get('title') and listing.get('price'):
                enriched.append(listing)
                continue
            preview = _fetch_car_preview(listing.get('link') or '')
            if preview:
                enriched.append({**listing, **{k: preview.get(k) for k in (
                    'title', 'price', 'mileage', 'year', 'image_url', 'fuel_type', 'body_type',
                ) if preview.get(k)}})
            else:
                enriched.append(listing)
        result['listings'] = enriched
        result['model'] = row
        if result.get('blocked') and not enriched:
            result['hint'] = (
                'Autotrader blocked automated search from this server. '
                'Open search_url in your browser, or run locally with make start and try Refresh.'
            )
        return jsonify(result), 200
    except Exception as e:
        app.logger.error(f'Error searching listings for model {model_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/cars/autotrader-search-url', methods=['GET'])
def cars_autotrader_search_url():
    """Build an Autotrader used search URL from query params."""
    make = (request.args.get('make') or '').strip()
    model = (request.args.get('model') or '').strip()
    if not make:
        return jsonify({'error': 'make is required'}), 400
    def _int_arg(name):
        raw = request.args.get(name)
        if raw in (None, ''):
            return None
        try:
            return int(raw)
        except ValueError:
            return None
    url = _build_autotrader_search_url(
        make,
        model,
        postcode=request.args.get('postcode'),
        price_from=_int_arg('price_from'),
        price_to=_int_arg('price_to'),
        year_from=_int_arg('year_from'),
        year_to=_int_arg('year_to'),
        max_mileage=_int_arg('max_mileage'),
        fuel_type=request.args.get('fuel_type'),
        body_type=request.args.get('body_type'),
    )
    return jsonify({'search_url': url})


# --------- Jobs I've seen (Work page: ha_jobs_seen) ---------
@app.route('/api/jobs-seen', methods=['GET'], strict_slashes=False)
def get_jobs_seen():
    """List all jobs seen from ha_jobs_seen."""
    if not supabase:
        return jsonify([]), 200
    try:
        r = supabase.table('ha_jobs_seen').select('*').order('created_at', desc=True).execute()
        return jsonify(r.data or []), 200
    except Exception as e:
        app.logger.error(f"Error fetching jobs seen: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/jobs-seen', methods=['POST'], strict_slashes=False)
def create_job_seen():
    """Create a job seen (title required; company, link, source, notes optional)."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        title = (data.get('title') or '').strip()
        if not title:
            return jsonify({'error': 'Title is required'}), 400
        payload = {
            'title': title,
            'company': (data.get('company') or '').strip() or None,
            'link': (data.get('link') or '').strip() or None,
            'source': (data.get('source') or '').strip() or None,
            'notes': (data.get('notes') or '').strip() or None,
        }
        r = supabase.table('ha_jobs_seen').insert(payload).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f"Error creating job seen: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/jobs-seen/<int:job_id>', methods=['PUT'])
def update_job_seen(job_id):
    """Update a job seen by id."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        update_data = {}
        if 'title' in data:
            title = (data.get('title') or '').strip()
            if not title:
                return jsonify({'error': 'Title cannot be empty'}), 400
            update_data['title'] = title
        if 'company' in data:
            update_data['company'] = (data.get('company') or '').strip() or None
        if 'link' in data:
            update_data['link'] = (data.get('link') or '').strip() or None
        if 'source' in data:
            update_data['source'] = (data.get('source') or '').strip() or None
        if 'notes' in data:
            update_data['notes'] = (data.get('notes') or '').strip() or None
        if not update_data:
            return jsonify({'error': 'No fields to update'}), 400
        r = supabase.table('ha_jobs_seen').update(update_data).eq('id', job_id).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else {}), 200
    except Exception as e:
        app.logger.error(f"Error updating job seen: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/jobs-seen/<int:job_id>', methods=['DELETE'])
def delete_job_seen(job_id):
    """Delete a job seen by id."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_jobs_seen').delete().eq('id', job_id).execute()
        return '', 204
    except Exception as e:
        app.logger.error(f"Error deleting job seen: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/jobs', methods=['GET'], strict_slashes=False)
def get_jobs():
    """List all jobs from ha_jobs_list."""
    if not supabase:
        return jsonify([]), 200
    try:
        r = supabase.table('ha_jobs_list').select('*').execute()
        data = r.data or []
        # Sort: pending first, then by date_due (earliest first; null last), then newest created.
        # date_due is a Postgres DATE -> serialized as YYYY-MM-DD so string ordering works.
        data.sort(
            key=lambda row: (
                1 if row.get('done') else 0,
                1 if not row.get('date_due') else 0,
                row.get('date_due') or '9999-12-31',
                row.get('created_at') or '',
            ),
            reverse=False,
        )
        # For identical keys we still want newest first among same due date.
        # Secondary stable sort by created_at desc.
        data.sort(key=lambda row: (row.get('created_at') or ''), reverse=True)
        data.sort(
            key=lambda row: (
                1 if row.get('done') else 0,
                1 if not row.get('date_due') else 0,
                row.get('date_due') or '9999-12-31',
            ),
            reverse=False,
        )
        return jsonify(data), 200
    except Exception as e:
        app.logger.error(f"Error fetching jobs: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/jobs', methods=['POST'], strict_slashes=False)
def create_job():
    """Create a new job."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'Name is required'}), 400
        payload = {
            'name': name,
            'assigned': (data.get('assigned') or '').strip() or None,
            'date_due': data.get('date_due') or None,
            'done': bool(data.get('done', False)),
            'country': (data.get('country') or '').strip() or None,
            'tags': data.get('tags') if isinstance(data.get('tags'), list) else [],
            'notes': (data.get('notes') or '').strip() or None,
        }
        r = supabase.table('ha_jobs_list').insert(payload).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f"Error creating job: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/jobs/<int:job_id>', methods=['PUT'])
def update_job(job_id):
    """Update a job by id."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        update_data = {}
        if 'name' in data:
            name = (data.get('name') or '').strip()
            if not name:
                return jsonify({'error': 'Name cannot be empty'}), 400
            update_data['name'] = name
        if 'assigned' in data:
            update_data['assigned'] = (data.get('assigned') or '').strip() or None
        if 'date_due' in data:
            update_data['date_due'] = data.get('date_due') or None
        if 'done' in data:
            update_data['done'] = bool(data.get('done', False))
        if 'country' in data:
            update_data['country'] = (data.get('country') or '').strip() or None
        if 'tags' in data:
            if isinstance(data['tags'], list):
                update_data['tags'] = data['tags']
            elif isinstance(data['tags'], str):
                update_data['tags'] = [t.strip() for t in data['tags'].split(',') if t.strip()]
            else:
                update_data['tags'] = []
        if 'notes' in data:
            update_data['notes'] = (data.get('notes') or '').strip() or None
        if not update_data:
            return jsonify({'error': 'No fields to update'}), 400
        update_data['updated_at'] = datetime.utcnow().isoformat()
        r = supabase.table('ha_jobs_list').update(update_data).eq('id', job_id).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else {}), 200
    except Exception as e:
        app.logger.error(f"Error updating job: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/jobs/<int:job_id>', methods=['DELETE'])
def delete_job(job_id):
    """Delete a job by id."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_jobs_list').delete().eq('id', job_id).execute()
        return '', 204
    except Exception as e:
        app.logger.error(f"Error deleting job: {e}")
        return jsonify({'error': str(e)}), 500


# --------- NEW: MUSWELL HILL "DESIGN SECTION" PAGES/EQUIVALENT ---------

@app.route('/muswell-hill/designs/')
def muswell_hill_designs_index():
    """Main Muswell Hill summary page - shows all rooms in MUSWELL_HILL_DESIGN_SECTIONS."""
    return render_template(
        'muswell_hill_index.html',
        muswell_sections=MUSWELL_HILL_DESIGN_SECTIONS,
        muswell_sections_order=MUSWELL_HILL_DESIGN_SECTIONS_ORDER,
    )

@app.route('/muswell-hill/designs/<room_slug>/')
def muswell_hill_design_section(room_slug):
    """Single Muswell Hill design section (room) page, with images copied in definition."""
    if room_slug not in MUSWELL_HILL_DESIGN_SECTIONS:
        abort(404)
    return render_template(
        'muswell_hill_design_section.html',
        room_slug=room_slug,
        section=MUSWELL_HILL_DESIGN_SECTIONS[room_slug],
        muswell_sections=MUSWELL_HILL_DESIGN_SECTIONS,
        muswell_sections_order=MUSWELL_HILL_DESIGN_SECTIONS_ORDER,
    )

# --------- END Muswell Hill design sections equivalent ---------

@app.route('/muswell-hill/products/')
def muswell_hill_products():
    """Muswell Hill products page: msw tag, appliances, baby (tag or category)."""
    return render_template(
        'muswell_hill_products.html',
        muswell_room='products',
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
    )


@app.route('/muswell-hill/baby/')
def muswell_hill_baby():
    """Muswell Hill Baby: products tagged baby, filterable by sub_category."""
    return render_template('muswell_hill_baby.html', muswell_room='baby')

@app.route('/hk/products/')
def hk_products():
    """HK products page: hk tag only."""
    return render_template(
        'hk_products.html',
        hk_room='products',
    )


@app.route('/products/')
def highgate_products():
    """All products: same UI as Muswell Hill products page, without MWH-only filter."""
    return render_template(
        'highgate_products.html',
        section_filter=None,
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
    )


@app.route('/baby/')
def baby_products_page():
    """Baby products: grouped by type (Clothes, Toys, etc.)."""
    return render_template(
        'baby_products.html',
        section_filter=None,
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
    )


@app.route('/muswell-hill/<room_slug>/')
def muswell_hill_room(room_slug):
    if room_slug not in MUSWELL_HILL_ROOMS:
        abort(404)
    room_info = MUSWELL_HILL_ROOMS[room_slug]
    # Fallback images from design sections when bucket listing returns none
    fallback_images = []
    if room_slug in MUSWELL_HILL_DESIGN_SECTIONS:
        for img in MUSWELL_HILL_DESIGN_SECTIONS[room_slug].get('images', []):
            fallback_images.append({'url': img['url'], 'name': img.get('alt', '')})
    return render_template(
        'muswell_hill_room.html',
        room_slug=room_slug,
        room_label=room_info['label'],
        bucket_prefix=room_info['prefix'],
        muswell_room=room_slug,
        fallback_images=fallback_images,
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
    )

@app.route('/designs/')
def designs_index():
    return redirect(url_for('index'), code=302)

@app.route('/designs/<section_id>/')
def design_section(section_id):
    if section_id not in DESIGN_SECTIONS:
        abort(404)
    sections = {section_id: DESIGN_SECTIONS[section_id]}
    product_room_filter = SECTION_TO_PRODUCT_ROOM.get(section_id)
    # Map section_id to room slug for Pinterest/room-ideas API
    room_slug = section_id  # Use section_id as room slug (e.g., 'master-bedroom')
    return render_template(
        'index.html',
        sections=sections,
        section_filter=section_id,
        room_slug=room_slug,
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
        show_photo_gallery=False,
        product_room_filter=product_room_filter,
    )

@app.route('/photo-gallery/')
def photo_gallery():
    return render_template(
        'index.html',
        sections={},
        section_filter='photo-gallery',
        all_sections=DESIGN_SECTIONS,
        sections_order=DESIGN_SECTIONS_ORDER,
        show_photo_gallery=True,
        carousel_images=PHOTO_GALLERY_IMAGES,
        product_room_filter=None,
    )

def _title_from_url(url):
    """Derive a readable product title from the URL path (e.g. Amazon /Product-Name/dp/...)."""
    try:
        parsed = urlparse(url)
        path = (parsed.path or '').strip('/')
        if not path:
            return None
        segments = [unquote(s) for s in path.split('/') if s]
        # Amazon: .../Product-Name/dp/ASIN/... or /gp/product/...
        if 'amazon' in (parsed.netloc or '').lower():
            for i, seg in enumerate(segments):
                if seg.lower() in ('dp', 'gp') and i > 0:
                    # title is the segment before /dp/ or /gp/
                    raw = segments[i - 1]
                    # replace hyphens with spaces, collapse multiple spaces
                    title = re.sub(r'[-_]+', ' ', raw).strip()
                    title = re.sub(r'\s+', ' ', title)
                    if len(title) > 3:
                        return title[:200] if len(title) > 200 else title
            # fallback: first path segment that looks like a name (not dp, ref, etc.)
            for seg in segments:
                if seg.lower() in ('dp', 'gp', 'ref', 's', 'pf'): continue
                if re.match(r'^[A-Z0-9]{10,}$', seg): continue  # ASIN
                raw = re.sub(r'[-_]+', ' ', unquote(seg)).strip()
                if len(raw) > 2:
                    return raw[:200]
        # Gumtree: /p/category/slug/123456
        if 'gumtree' in (parsed.netloc or '').lower() and len(segments) >= 2:
            slug = segments[-2] if segments[-1].isdigit() else segments[-1]
            raw = re.sub(r'[-_]+', ' ', unquote(slug)).strip()
            if raw:
                return raw[:200]
        # IKEA: /gb/en/p/product-name-articleid/ - last segment is slug, often ends with article number
        if 'ikea' in (parsed.netloc or '').lower() and segments:
            for seg in reversed(segments):
                if seg.isdigit() or seg.lower() in ('p', 'en', 'gb', 'gb-en'): continue
                if '-' in seg:
                    # strip trailing -articleNumber (e.g. -50571257)
                    raw = re.sub(r'-\d{6,}$', '', seg)
                    raw = re.sub(r'[-_]+', ' ', unquote(raw)).strip()
                    if len(raw) > 2:
                        return raw[:200].title()
        # Habitat: /product/123 - no title in URL
        if 'habitat' in (parsed.netloc or '').lower():
            pass  # rely on og:title from fetch
        # H&M: /en_gb/productpage.1309171001.html -> use product code as a usable label
        if 'hm.com' in (parsed.netloc or '').lower() and segments:
            m = re.search(r'productpage\.(\d{6,})', '/'.join(segments), re.I)
            if m:
                return f"H&M {m.group(1)}"
        # Dusk: /products/avery-acacia-wood-6-drawer-chest-walnut
        if 'dusk' in (parsed.netloc or '').lower():
            if 'products' in [s.lower() for s in segments] and len(segments) >= 2:
                idx = next((i for i, s in enumerate(segments) if s.lower() == 'products'), -1)
                if idx >= 0 and idx + 1 < len(segments):
                    raw = re.sub(r'[-_]+', ' ', unquote(segments[idx + 1])).strip()
                    if len(raw) > 2:
                        return raw[:200].title()
        # John Lewis: /john-lewis-arcade-jute-rich-rug-multi/p114108377
        if 'johnlewis' in (parsed.netloc or '').lower() and segments:
            for i, seg in enumerate(segments):
                if re.match(r'^p\d{6,}$', seg, re.I) and i > 0:
                    raw = re.sub(r'[-_]+', ' ', unquote(segments[i - 1])).strip()
                    if len(raw) > 2:
                        return raw[:200].title()
            if segments and '-' in segments[0]:
                raw = re.sub(r'[-_]+', ' ', unquote(segments[0])).strip()
                if len(raw) > 2:
                    return raw[:200].title()
        # Daals: /products/izzy-curved-rattan-coffee-table-walnut
        if 'daals' in (parsed.netloc or '').lower():
            if 'products' in [s.lower() for s in segments] and len(segments) >= 2:
                idx = next((i for i, s in enumerate(segments) if s.lower() == 'products'), -1)
                if idx >= 0 and idx + 1 < len(segments):
                    raw = re.sub(r'[-_]+', ' ', unquote(segments[idx + 1])).strip()
                    if len(raw) > 2:
                        return raw[:200].title()
        # Dunelm: /product/scallop-wide-sideboard-1000264689
        if 'dunelm' in (parsed.netloc or '').lower() and segments:
            if 'product' in [s.lower() for s in segments]:
                idx = next((i for i, s in enumerate(segments) if s.lower() == 'product'), -1)
                if idx >= 0 and idx + 1 < len(segments):
                    seg = segments[idx + 1]
                    raw = re.sub(r'-\d{7,}$', '', seg)  # strip trailing product id
                    raw = re.sub(r'[-_]+', ' ', unquote(raw)).strip()
                    if len(raw) > 2:
                        return raw[:200].title()
        # Wayfair: .../pdp/slug-u003178290.html
        if 'wayfair' in (parsed.netloc or '').lower() and segments:
            for seg in segments:
                if seg.lower() == 'pdp' or not seg.lower().endswith('.html'):
                    continue
                base = seg[:-5] if seg.lower().endswith('.html') else seg
                base = re.sub(r'-u\d+$', '', base, flags=re.I)
                raw = re.sub(r'[-_]+', ' ', unquote(base)).strip()
                if len(raw) > 2:
                    return raw[:200].title()
        # Temu: /uk/product-slug-g-603686810058174.html
        if 'temu.com' in (parsed.netloc or '').lower():
            m = re.search(r'/([^/]+)-g-\d+\.html', path, re.I)
            if m:
                slug = m.group(1)
                raw = re.sub(r'--+', ' & ', slug)
                raw = re.sub(r'-+', ' ', raw).strip()
                if len(raw) > 3:
                    return raw[:200].title()
        # Urban Outfitters: /en-gb/shop/.../spindle-arch-storage-shelf
        if 'urbanoutfitters' in (parsed.netloc or '').lower() and segments:
            for seg in reversed(segments):
                if seg.lower() in ('en-gb', 'shop', 'hybrid', 'en-us'): continue
                if '-' in seg and not re.match(r'^\d+$', seg):
                    raw = re.sub(r'[-_]+', ' ', unquote(seg)).strip()
                    if len(raw) > 2:
                        return raw[:200].title()
        # Zara Home: /gb/ombre-linen-tablecloth-x-collagerie-l47709021
        if 'zarahome' in (parsed.netloc or '').lower() and segments:
            for seg in segments:
                if seg.lower() in ('gb', 'us', 'ie', 'fr', 'de', 'es', 'it', 'nl'): continue
                if '-' in seg:
                    raw = re.sub(r'-l\d+$', '', seg, flags=re.I)
                    raw = re.sub(r'[-_]+', ' ', unquote(raw)).strip()
                    if len(raw) > 2:
                        return raw[:200].title()
        # Carousell: /p/product-name-slug-123456789/
        if 'carousell' in (parsed.netloc or '').lower() and segments:
            if 'p' in [s.lower() for s in segments]:
                idx = next((i for i, s in enumerate(segments) if s.lower() == 'p'), -1)
                if idx >= 0 and idx + 1 < len(segments):
                    seg = segments[idx + 1]
                    # Remove trailing ID if present (e.g., -1423101461)
                    raw = re.sub(r'-\d{8,}$', '', seg)
                    raw = re.sub(r'[-_]+', ' ', unquote(raw)).strip()
                    if len(raw) > 2:
                        return raw[:200].title()
        # TK Maxx: .../iridescent-dry-erase-board-24x18cm/p/64069613
        if 'tkmaxx' in (parsed.netloc or '').lower() and len(segments) >= 3:
            if segments[-2].lower() == 'p' and segments[-1].isdigit():
                raw = re.sub(r'[-_+]+', ' ', unquote(segments[-3])).strip()
                if len(raw) > 2:
                    return raw[:200].title()
        # Generic: use last non-numeric segment
        for seg in reversed(segments):
            if seg.isdigit(): continue
            raw = re.sub(r'[-_]+', ' ', unquote(seg)).strip()
            if len(raw) > 1:
                return raw[:200]
        return segments[-1][:200] if segments else None
    except Exception:
        return None


def _website_name_from_url(url):
    """Get display name for the site from URL host."""
    try:
        host = urlparse(url).netloc or ''
        host_lower = host.replace('www.', '').lower()
        if 'carousell' in host_lower:
            return 'Carousell'
        if 'amazon.' in host_lower:
            return 'Amazon'
        if 'hulalahome' in host_lower or 'hulala' in host_lower:
            return 'Hulala Home'
        if 'gumtree' in host_lower:
            return 'Gumtree'
        if 'ikea' in host_lower:
            return 'IKEA'
        if 'habitat' in host_lower:
            return 'Habitat'
        if 'johnlewis' in host_lower:
            return 'John Lewis'
        if 'zarahome' in host_lower:
            return 'Zara Home'
        if 'dusk' in host_lower:
            return 'Dusk'
        if 'daals' in host_lower:
            return 'Daals'
        if 'made' in host_lower:
            return 'Made'
        if 'dunelm' in host_lower:
            return 'Dunelm'
        if 'the-saleroom.com' in host_lower or host_lower.endswith('saleroom.com'):
            return 'The Saleroom'
        if 'southgateauctionrooms.com' in host_lower:
            return 'Southgate Auction Rooms'
        if 'wayfair' in host_lower:
            return 'Wayfair'
        if 'tkmaxx' in host_lower or 'tk maxx' in host_lower:
            return 'TK Maxx'
        if 'urbanoutfitters' in host_lower:
            return 'Urban Outfitters'
        if 'next.' in host_lower and 'next.co' in host_lower:
            return 'Next'
        if 'hm.com' in host_lower or (host_lower.startswith('hm.') or host_lower == 'hm'):
            return 'H&M'
        if 'etsy.com' in host_lower:
            return 'Etsy'
        if 'temu.com' in host_lower:
            return 'Temu'
        part = host.split('.')[-2] if '.' in host else host
        if part:
            return part[:1].upper() + part[1:].lower()
    except Exception:
        pass
    return None


def _normalize_4rgos_image_url(img_url):
    """Convert Habitat/Argos 4rgos.it image URLs to the high-quality /i/ format.
    e.g. //media.4rgos.it/s/Argos/8866497_R_SET?... -> https://media.4rgos.it/i/Argos/8866497_R_Z001A?w=1500&h=1500&qlt=70&fmt=webp
    """
    if not img_url or 'media.4rgos.it' not in img_url:
        return img_url
    try:
        # Normalize protocol
        url = img_url.strip()
        if url.startswith('//'):
            url = 'https:' + url
        parsed = urlparse(url)
        path = (parsed.path or '').strip('/')
        # Match /s/Argos/8866497_R_SET or /i/Argos/8866497_R_Z001A or similar
        m = re.search(r'(?:s|i)/Argos/(\d+)(?:_[^/]+)?', path, re.I)
        if not m:
            return img_url
        product_id = m.group(1)
        return f'https://media.4rgos.it/i/Argos/{product_id}_R_Z001A?w=1500&h=1500&qlt=70&fmt=webp'
    except Exception:
        return img_url


def _normalize_image_url(img_url):
    """Normalize image URLs (protocol-relative, site-specific transforms)."""
    if not img_url:
        return img_url
    try:
        out = str(img_url).strip()
        if out.startswith('//'):
            out = 'https:' + out
        out = _normalize_4rgos_image_url(out) or out
        return out
    except Exception:
        return img_url


def _amazon_image_from_soup(soup):
    """Best-effort extraction of Amazon product image URL."""
    # Common metadata fallback first
    meta_candidates = [
        soup.find('meta', property='og:image:secure_url'),
        soup.find('meta', attrs={'name': 'twitter:image'}),
        soup.find('meta', attrs={'name': 'twitter:image:src'}),
    ]
    for tag in meta_candidates:
        if tag and tag.get('content'):
            return tag['content'].strip()

    # Amazon product image element
    landing = soup.find(id='landingImage')
    if landing:
        old_hires = (landing.get('data-old-hires') or '').strip()
        if old_hires:
            return old_hires

        dynamic = (landing.get('data-a-dynamic-image') or '').strip()
        if dynamic:
            try:
                parsed = json.loads(dynamic)
                if isinstance(parsed, dict) and parsed:
                    # choose the largest candidate by width*height when provided
                    best_url = max(
                        parsed.items(),
                        key=lambda kv: (kv[1][0] * kv[1][1]) if isinstance(kv[1], list) and len(kv[1]) >= 2 else 0
                    )[0]
                    if best_url:
                        return best_url
            except Exception:
                m = re.search(r'https://[^"\\]+', dynamic)
                if m:
                    return m.group(0)

        src = (landing.get('src') or '').strip()
        if src:
            return src

    # Additional fallback: any image with data-old-hires
    img_with_old = soup.find('img', attrs={'data-old-hires': True})
    if img_with_old:
        old_hires = (img_with_old.get('data-old-hires') or '').strip()
        if old_hires:
            return old_hires
        src = (img_with_old.get('src') or '').strip()
        if src:
            return src

    return None


def _wayfair_clean_title(title):
    """Strip Wayfair marketing suffixes (e.g. '| Wayfair.co.uk', '| Reviews | Wayfair')."""
    if not title:
        return title
    t = title.strip()
    t = re.sub(r'\s*[&|]\s*Reviews\s*\|\s*Wayfair.*$', '', t, flags=re.I).strip()
    t = re.sub(r'\s*\|\s*Wayfair(?:\.co\.uk|\.com)?\s*$', '', t, flags=re.I).strip()
    return t


def _walk_json_ld_nodes(data):
    """Yield dict nodes from JSON-LD payload (handles @graph and nested lists)."""
    if isinstance(data, dict):
        yield data
        graph = data.get('@graph')
        if isinstance(graph, list):
            for item in graph:
                yield from _walk_json_ld_nodes(item)
    elif isinstance(data, list):
        for item in data:
            yield from _walk_json_ld_nodes(item)


def _json_ld_price_from_node(node):
    """Extract a displayable price string from Product / Offer-like JSON-LD dict."""
    if not isinstance(node, dict):
        return None
    types = node.get('@type')
    type_list = types if isinstance(types, list) else ([types] if types else [])
    type_names = {str(t) for t in type_list if t}

    def pick_offers(offers):
        if isinstance(offers, dict):
            candidates = [offers]
        elif isinstance(offers, list):
            candidates = [o for o in offers if isinstance(o, dict)]
        else:
            return None
        for off in candidates:
            if not isinstance(off, dict):
                continue
            p = off.get('price')
            if p is None and isinstance(off.get('priceSpecification'), dict):
                p = off['priceSpecification'].get('price')
            if p is None:
                p = off.get('lowPrice') or off.get('highPrice')
            if p is not None:
                cur = off.get('priceCurrency') or ''
                ps = str(p).strip()
                if cur.upper() == 'GBP' and ps and not ps.startswith('£'):
                    return '£' + ps
                if ps.startswith('£') or ps.startswith('$'):
                    return ps
                return ps
        return None

    if 'Product' in type_names or 'IndividualProduct' in type_names:
        pr = pick_offers(node.get('offers'))
        if pr:
            return pr
    if 'Offer' in type_names or 'AggregateOffer' in type_names:
        pr = pick_offers(node)
        if pr:
            return pr
    return None


def _wayfair_extract_price(soup):
    """Wayfair PDP: prefer JSON-LD offer price, then '£sale RRP' pattern (avoid Klarna snippets)."""
    for script in soup.find_all('script', type='application/ld+json'):
        if not script.string or 'price' not in script.string.lower():
            continue
        try:
            data = json.loads(script.string)
        except Exception:
            continue
        for node in _walk_json_ld_nodes(data):
            pr = _json_ld_price_from_node(node)
            if pr:
                pnorm = str(pr).strip()
                if not pnorm.startswith('£'):
                    pnorm = '£' + pnorm.lstrip('$').strip()
                return re.sub(r'^£+', '£', pnorm)
    try:
        text = soup.get_text(' ', strip=True)
        m = re.search(r'£\s*([\d,]+(?:\.\d{2})?)\s+RRP\b', text, re.I)
        if m:
            return '£' + m.group(1).replace(',', '')
        for m in re.finditer(r'£\s*([\d,]+(?:\.\d{2})?)', text):
            span = max(0, m.start() - 50)
            end = min(len(text), m.end() + 80)
            snippet = text[span:end].lower()
            if any(x in snippet for x in ('klarna', 'interest-free', 'payments', '/month', 'per month')):
                continue
            val = m.group(1).replace(',', '')
            try:
                fv = float(val)
            except ValueError:
                continue
            if 3 <= fv <= 50000:
                return '£' + val
    except Exception:
        pass
    return None


def _wayfair_primary_image_from_soup(soup, page_url):
    """Pick a main product image when og:image is missing (common for some Wayfair responses)."""
    try:
        base_host = (urlparse(page_url).netloc or '').lower()
        best = None
        best_area = 0
        for img in soup.find_all('img'):
            src = (img.get('src') or img.get('data-src') or img.get('data-lazy-src') or '').strip()
            if not src or src.startswith('data:'):
                continue
            if 'wayfair' not in src.lower() and 'scene7' not in src.lower() and 'wfcdn' not in src.lower():
                continue
            low = src.lower()
            if any(x in low for x in ('logo', 'icon', 'sprite', 'pixel', '1x1', 'tracking')):
                continue
            w = int(img.get('width') or 0) or 0
            h = int(img.get('height') or 0) or 0
            area = w * h if w and h else 400 * 400
            if area > best_area:
                best_area = area
                best = src
        if best:
            if best.startswith('//'):
                return 'https:' + best
            if best.startswith('/') and base_host:
                return 'https://' + base_host + best
        return None
    except Exception:
        return None


def _hulalahome_extract_price(soup):
    """Hulala Home PDP: extract the main product price (avoid cart header £0.00, etc)."""
    # JSON-LD often has the cleanest `offers.price`
    try:
        candidates = []
        for script in soup.find_all('script', type='application/ld+json'):
            if not script.string:
                continue
            try:
                data = json.loads(script.string)
            except Exception:
                continue
            for node in _walk_json_ld_nodes(data):
                if isinstance(node, dict) and 'price' in node:
                    p = node.get('price')
                    if p is None:
                        continue
                    try:
                        val = float(str(p).replace(',', '').strip())
                    except Exception:
                        continue
                    # Avoid header/placeholder values like 0.00; keep reasonable price range.
                    if val > 1 and val < 100000:
                        candidates.append(val)
        if candidates:
            # Hulala pages typically show just one product price in JSON-LD; take max as a safe default.
            return '£' + str(max(candidates)).rstrip('0').rstrip('.') if '.' in str(max(candidates)) else '£' + str(max(candidates))
    except Exception:
        pass

    # Fallback: find all £xx.xx, but ignore small/placeholder and payment snippets.
    try:
        text = soup.get_text(' ', strip=True)
        matches = list(re.finditer(r'£\s*([\d,]+(?:\.\d{2})?)', text))
        best = None
        for m in matches:
            raw = (m.group(1) or '').replace(',', '').strip()
            try:
                val = float(raw)
            except Exception:
                continue
            if val <= 1 or val >= 100000:
                continue
            snippet = text[max(0, m.start() - 60):min(len(text), m.end() + 60)].lower()
            if any(x in snippet for x in ('klarna', 'interest-free', 'payments', '/month', 'per month')):
                continue
            # Prefer the first plausible main price; if none, keep max.
            if best is None:
                best = (val, m.group(0))
                break
            if best and val > best[0]:
                best = (val, m.group(0))
        if best:
            # Normalize to `£169.99` format if regex captured it already.
            return best[1].replace('£', '£').replace('££', '£')
    except Exception:
        pass

    return None


def _made_extract_price(soup):
    """MADE.com: extract product price from JSON-LD/meta, fallback to text scan."""
    # JSON-LD first (Product/Offer)
    try:
        for script in soup.find_all('script', type='application/ld+json'):
            if not script.string or 'price' not in script.string.lower():
                continue
            try:
                data = json.loads(script.string)
            except Exception:
                continue
            for node in _walk_json_ld_nodes(data):
                pr = _json_ld_price_from_node(node)
                if pr:
                    pnorm = str(pr).strip()
                    if not pnorm.startswith('£') and re.search(r'^\d', pnorm):
                        pnorm = '£' + pnorm
                    return re.sub(r'^£+', '£', pnorm)
    except Exception:
        pass

    # Meta tags sometimes include price
    try:
        for name in ('product:price:amount', 'og:price:amount'):
            tag = soup.find('meta', property=name)
            if tag and tag.get('content'):
                amt = tag['content'].strip()
                if amt and re.match(r'^\d+(\.\d{1,2})?$', amt):
                    return '£' + amt
        tag = soup.find('meta', attrs={'name': 'twitter:data1'})
        if tag and tag.get('content') and '£' in tag['content']:
            m = re.search(r'£\s*[\d,]+(?:\.\d{2})?', tag['content'])
            if m:
                return m.group(0).replace('£ ', '£')
    except Exception:
        pass

    # Last resort: scan visible text for plausible £ amounts
    try:
        text = soup.get_text(' ', strip=True)
        for m in re.finditer(r'£\s*([\d,]+)(?:\.(\d{2}))?', text):
            whole = (m.group(1) or '').replace(',', '')
            dec = m.group(2) or '00'
            try:
                val = float(whole + '.' + dec)
            except Exception:
                continue
            if 5 <= val <= 50000:
                return m.group(0).replace('£ ', '£')
    except Exception:
        pass
    return None


def _tkmaxx_extract_price(soup):
    """TK Maxx UK PDP: sale price near the product (avoid nav 'over £50' and delivery fees)."""
    try:
        for script in soup.find_all('script', type='application/ld+json'):
            if not script.string or 'price' not in script.string.lower():
                continue
            try:
                data = json.loads(script.string)
            except Exception:
                continue
            for node in _walk_json_ld_nodes(data):
                pr = _json_ld_price_from_node(node)
                if pr:
                    pnorm = str(pr).strip()
                    if not pnorm.startswith('£') and re.search(r'^\d', pnorm):
                        pnorm = '£' + pnorm
                    return re.sub(r'^£+', '£', pnorm)
    except Exception:
        pass

    # Inline JSON in generic script tags (TK Maxx often embeds product data outside ld+json)
    try:
        for script in soup.find_all('script'):
            if not script.string or 'price' not in script.string.lower():
                continue
            if script.get('type') == 'application/ld+json':
                continue
            blob = script.string
            for pat in (
                r'"(?:price|currentPrice|nowPrice|salePrice|listPrice)"\s*:\s*"?([\d.,]+)"?',
                r"'(?:price|currentPrice)'\s*:\s*'([\d.,]+)'",
                r'price["\']?\s*:\s*["\']?£?\s*([\d.,]+)',
            ):
                m = re.search(pat, blob, re.I)
                if m:
                    raw = m.group(1).replace(',', '').strip()
                    try:
                        val = float(raw)
                        if 0.5 <= val <= 50000:
                            return '£' + raw.split('.')[0] + ('.' + raw.split('.')[1][:2] if '.' in raw else '')
                    except ValueError:
                        pass
    except Exception:
        pass

    # Meta / microdata
    try:
        for prop in ('product:price:amount', 'og:price:amount'):
            tag = soup.find('meta', property=prop)
            if tag and tag.get('content'):
                amt = tag['content'].strip().replace(',', '')
                if amt and re.match(r'^\d+(\.\d{1,2})?$', amt):
                    return '£' + amt
        ip = soup.find(attrs={'itemprop': 'price'})
        if ip and ip.get('content'):
            c = str(ip['content']).strip().replace(',', '')
            if c and re.match(r'^\d+(\.\d{1,2})?$', c):
                return '£' + c
    except Exception:
        pass

    def _snippet_bad_delivery(snippet_lower):
        if not snippet_lower:
            return True
        return any(
            x in snippet_lower
            for x in (
                'free click', 'free standard', 'over £', 'delivery', 'collect £',
                'next day', 'order by', 'returns',
            )
        )

    def _snippet_bad_promo(snippet_lower):
        """Exclude RRP / was / clearance line prices when scanning full page."""
        if not snippet_lower:
            return False
        return any(
            x in snippet_lower
            for x in ('rrp', 'before clearance', 'was £', 'save £')
        )

    # Text immediately after <h1> (main product price is usually here, e.g. £4.50)
    try:
        h1 = soup.find('h1')
        if h1:
            parts = []
            cur = h1
            for _ in range(25):
                cur = cur.next_sibling
                if cur is None:
                    break
                if hasattr(cur, 'get_text'):
                    t = cur.get_text(' ', strip=True)
                    if t:
                        parts.append(t)
                if len(' '.join(parts)) > 400:
                    break
            blob = ' '.join(parts)
            for m in re.finditer(r'£\s*([\d,]+(?:\.\d{2})?)', blob):
                sn = blob[max(0, m.start() - 40):min(len(blob), m.end() + 40)].lower()
                if _snippet_bad_delivery(sn):
                    continue
                return '£' + m.group(1).replace(',', '')
    except Exception:
        pass

    # h1 is often inside a wrapper; price may not be immediate next siblings
    try:
        h1 = soup.find('h1')
        if h1:
            candidates = [h1.parent, h1.find_parent('article'), h1.find_parent('section'), h1.find_parent('main')]
            seen = set()
            for anc in candidates:
                if not anc or id(anc) in seen or not hasattr(anc, 'get_text'):
                    continue
                seen.add(id(anc))
                blob = anc.get_text(' ', strip=True)
                if len(blob) < 10 or len(blob) > 12000:
                    continue
                for m in re.finditer(r'£\s*([\d,]+(?:\.\d{2})?)', blob):
                    sn = blob[max(0, m.start() - 40):min(len(blob), m.end() + 40)].lower()
                    if _snippet_bad_delivery(sn) or _snippet_bad_promo(sn):
                        continue
                    return '£' + m.group(1).replace(',', '')
    except Exception:
        pass

    # Fallback: scan page text, skip obvious delivery / promo lines
    try:
        text = soup.get_text(' ', strip=True)
        for m in re.finditer(r'£\s*([\d,]+(?:\.\d{2})?)', text):
            sn = text[max(0, m.start() - 50):min(len(text), m.end() + 50)].lower()
            if _snippet_bad_delivery(sn) or _snippet_bad_promo(sn):
                continue
            val = m.group(1).replace(',', '')
            try:
                fv = float(val)
            except ValueError:
                continue
            if 0.5 <= fv <= 20000:
                return '£' + val
    except Exception:
        pass
    return None


def _tkmaxx_image_from_soup(soup):
    """Best-effort main product image for TK Maxx PDP."""
    try:
        for script in soup.find_all('script', type='application/ld+json'):
            if not script.string or 'image' not in script.string.lower():
                continue
            try:
                data = json.loads(script.string)
            except Exception:
                continue
            for node in _walk_json_ld_nodes(data):
                if not isinstance(node, dict):
                    continue
                typ = node.get('@type')
                types = typ if isinstance(typ, list) else ([typ] if typ else [])
                if 'Product' not in {str(t) for t in types if t} and 'ProductGroup' not in {str(t) for t in types if t}:
                    continue
                img = node.get('image')
                if isinstance(img, str) and img.startswith('http'):
                    return img
                if isinstance(img, list) and img and isinstance(img[0], str):
                    return img[0]
                if isinstance(img, dict) and img.get('url'):
                    return img['url']
    except Exception:
        pass
    try:
        og = soup.find('meta', property='og:image')
        if og and og.get('content'):
            return og['content'].strip()
        tw = soup.find('meta', attrs={'name': 'twitter:image'})
        if tw and tw.get('content'):
            return tw['content'].strip()
    except Exception:
        pass
    try:
        for img in soup.find_all('img'):
            src = (img.get('src') or img.get('data-src') or img.get('data-lazy-src') or '').strip()
            if not src or src.startswith('data:'):
                continue
            low = src.lower()
            if not any(x in low for x in ('tkmaxx', 'tjmaxx', 'akamaized', 'scene7', 'ismedia')):
                continue
            if any(x in low for x in ('logo', 'icon', 'sprite', 'payment', 'trust')):
                continue
            if src.startswith('//'):
                return 'https:' + src
            return src
    except Exception:
        pass
    return None


def _tkmaxx_is_placeholder_or_block_html(html):
    """TK Maxx / Akamai often returns 403 + branded 'Something went wrong' with no PDP data."""
    if not html or len(html) < 400:
        return True
    t = html.lower()
    if '<title>access denied</title>' in t:
        return True
    if "you don't have permission to access" in t:
        return True
    if 'tkmaxx.com: something went wrong' in t:
        return True
    if 'something went wrong' in t and 'looking to shop?' in t:
        return True
    return False


def _tkmaxx_html_has_product_signals(html):
    if not html or len(html) < 1500:
        return False
    low = html.lower()
    if 'application/ld+json' in low and 'product' in low:
        return True
    if 'og:image' in low and '/p/' in low:
        return True
    if 'itemprop="price"' in low or "itemprop='price'" in low:
        return True
    return False


def _tkmaxx_fetch_product_soup(url):
    """
    TK Maxx often responds 403 to the default UA while still sending a placeholder HTML body.
    Try several UAs; do not use raise_for_status so we can inspect the body.
    """
    attempts = [
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1',
        'facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)',
        'Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)',
    ]
    headers_base = {
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-GB,en;q=0.9',
        'Referer': 'https://www.tkmaxx.com/',
    }
    session = requests.Session()
    try:
        warm_h = {
            **headers_base,
            'User-Agent': attempts[0],
        }
        session.get('https://www.tkmaxx.com/', headers=warm_h, timeout=18, allow_redirects=True)
    except Exception:
        pass
    for ua in attempts:
        h = {**headers_base, 'User-Agent': ua}
        try:
            timeout = 25 if 'facebook' in ua.lower() or 'googlebot' in ua.lower() else 22
            r = session.get(url, headers=h, timeout=timeout, allow_redirects=True)
        except Exception:
            continue
        text = r.text or ''
        if _tkmaxx_is_placeholder_or_block_html(text):
            continue
        if r.status_code >= 400 and not _tkmaxx_html_has_product_signals(text):
            continue
        return BeautifulSoup(text, 'html.parser')
    return None


def _temu_title_from_path(path):
    """Readable title from Temu product slug (…-g-123.html)."""
    m = re.search(r'/([^/]+)-g-\d+\.html', path or '', re.I)
    if not m:
        return None
    slug = m.group(1)
    raw = re.sub(r'--+', ' & ', slug)
    raw = re.sub(r'-+', ' ', raw).strip()
    return raw[:200].title() if len(raw) > 3 else None


def _temu_preview_from_url(url):
    """Temu often embeds gallery image (and hints) in the URL query string."""
    out = {}
    try:
        parsed = urlparse(url)
        if 'temu.com' not in (parsed.netloc or '').lower():
            return out
        out['website_name'] = 'Temu'
        title = _temu_title_from_path(parsed.path)
        if title:
            out['title'] = title
        qs = parse_qs(parsed.query, keep_blank_values=False)
        for key in ('top_gallery_url', 'gallery_url', 'img_url', 'image_url'):
            for val in qs.get(key) or []:
                img = unquote((val or '').strip())
                if img.startswith('http') and ('kwcdn' in img or 'temu' in img.lower()):
                    out['image_url'] = _normalize_image_url(img)
                    break
            if out.get('image_url'):
                break
        ext_vals = qs.get('_oak_rec_ext_1') or []
        if ext_vals and not out.get('price'):
            raw_ext = (ext_vals[0] or '').strip()
            price_minor = None
            if raw_ext.isdigit():
                price_minor = int(raw_ext)
            else:
                try:
                    padded = raw_ext + '=' * (-len(raw_ext) % 4)
                    decoded = base64.b64decode(padded).decode('utf-8', errors='ignore').strip()
                    if decoded.isdigit():
                        price_minor = int(decoded)
                except Exception:
                    pass
            if price_minor is not None and price_minor > 0:
                if price_minor >= 100:
                    out['price'] = f'£{price_minor / 100:.2f}'.replace('.00', '')
                else:
                    out['price'] = f'£{price_minor}'
    except Exception:
        pass
    return out


def _temu_images_from_html(html_text):
    """Find product gallery URLs in Temu page HTML (often JS-rendered)."""
    if not html_text:
        return None
    skip = ('logo', 'avatar', 'icon', 'sprite', 'placeholder', 'blank', 'loading')
    patterns = [
        r'https://img[a-z0-9-]*\.kwcdn\.com/local-goods-img/[^\s"\'<>\\]+',
        r'https://img[a-z0-9-]*\.kwcdn\.com/goods-img/[^\s"\'<>\\]+',
        r'https://img[a-z0-9-]*\.kwcdn\.com/[^\s"\'<>\\]+\.(?:jpe?g|webp|png)',
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, html_text, re.I):
            candidate = match.group(0).rstrip('\\')
            lower = candidate.lower()
            if any(token in lower for token in skip):
                continue
            return _normalize_image_url(candidate)
    return None


def _price_from_json_ld_scripts(soup):
    """Extract a display price from JSON-LD Product nodes."""
    try:
        for script in soup.find_all('script', type='application/ld+json'):
            if not script.string:
                continue
            try:
                data = json.loads(script.string)
            except Exception:
                continue
            nodes = data if isinstance(data, list) else [data]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                off = None
                if node.get('@type') == 'Product':
                    off = node.get('offers')
                elif node.get('@type') == 'Offer':
                    off = node
                if isinstance(off, list) and off:
                    off = off[0]
                if isinstance(off, dict):
                    cur = (off.get('priceCurrency') or 'GBP').upper()
                    sym = '£' if cur == 'GBP' else ('$' if cur == 'USD' else '£')
                    low = off.get('lowPrice') or off.get('price')
                    high = off.get('highPrice')
                    if low is not None:
                        low_s = str(low).replace(',', '')
                        if high is not None and str(high) != str(low):
                            return f'{sym}{low_s} – {sym}{str(high).replace(",", "")}'
                        return f'{sym}{low_s}'
    except Exception:
        pass
    return None


def _auction_gbp_estimate_from_text(text):
    """Parse auction estimate / guide price ranges into £lo – £hi."""
    if not text:
        return None
    est = re.search(
        r"Auctioneer'?s estimate\s*([\d,]+)\s*GBP\s*[-–]\s*([\d,]+)\s*GBP",
        text,
        re.I,
    )
    if est:
        lo = est.group(1).replace(',', '')
        hi = est.group(2).replace(',', '')
        return f'£{lo} – £{hi}'
    gp = re.search(
        r'Guide price:\s*£?\s*([\d,]+)\s*[-–]\s*£?\s*([\d,]+)',
        text,
        re.I,
    )
    if gp:
        lo = gp.group(1).replace(',', '')
        hi = gp.group(2).replace(',', '')
        return f'£{lo} – £{hi}'
    return None


def _fetch_product_preview(url):
    """Fetch a URL and extract title, image_url, website_name, price. Returns dict (at least title from URL + website_name)."""
    if not url or not url.startswith(('http://', 'https://')):
        return None
    out = {}
    # Always set website_name and URL-derived title so we have something even when fetch fails
    out['website_name'] = _website_name_from_url(url)
    url_title = _title_from_url(url)
    if url_title:
        out['title'] = url_title

    host = (urlparse(url).netloc or '').lower()

    if 'temu.com' in host:
        for key, val in _temu_preview_from_url(url).items():
            if val and not out.get(key):
                out[key] = val

    def _do_fetch(user_agent=None, timeout=None):
        headers = {
            'User-Agent': user_agent or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-GB,en;q=0.9',
        }
        wait = timeout if timeout is not None else (22 if 'tkmaxx' in host else 10)
        r = requests.get(url, headers=headers, timeout=wait, allow_redirects=True)
        r.raise_for_status()
        return BeautifulSoup(r.text, 'html.parser')

    try:
        if 'tkmaxx' in host:
            soup = _tkmaxx_fetch_product_soup(url)
            if soup is None:
                app.logger.warning(
                    'Product preview: TK Maxx returned no usable PDP (bot block / placeholder) for %s',
                    url[:120],
                )
                return out if out.get('title') or out.get('website_name') else None
        else:
            soup = _do_fetch()
    except Exception as e:
        app.logger.warning(f"Product preview fetch failed for {url[:80]}: {e}")
        # Retry with a different User-Agent for known retailers (sometimes returns different HTML)
        retry_domains = (
            'amazon', 'habitat', 'ikea', 'wayfair', 'hulalahome', 'made.com', 'made', 'tkmaxx', 'hm.com',
            'the-saleroom.com', 'saleroom.com', 'etsy.com', 'temu.com',
        )
        if any(d in url.lower() for d in retry_domains):
            try:
                soup = _do_fetch(user_agent='Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)')
            except Exception as e2:
                app.logger.warning(f"Product preview retry failed: {e2}")
                return out if out.get('title') or out.get('website_name') else None
        else:
            return out if out.get('title') or out.get('website_name') else None

    # H&M frequently blocks server-side fetches (Akamai / bot protection).
    # Detect it and return a usable fallback + signal to the UI.
    if 'hm.com' in host:
        try:
            title_tag = soup.find('title')
            title_text = (title_tag.get_text() or '').strip().lower() if title_tag else ''
            page_text = (soup.get_text(' ', strip=True) or '').strip().lower()
            if 'access denied' in title_text or ('access denied' in page_text and 'permission to access' in page_text):
                out['blocked'] = True
                out['blocked_reason'] = 'H&M blocks automated previews; please fill manually.'
                return out
        except Exception:
            pass

    # Some retailers (incl. MADE) expose richer OG data to social-crawler UAs.
    # Only do this when we haven't got a price yet (price is extracted later) and og tags are thin.
    try:
        if ('made.com' in host) and (not soup.find('meta', property='og:image') or not soup.find('meta', property='og:title')):
            social_soup = _do_fetch(user_agent='facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)')
            # Merge OG title/image if missing
            if not soup.find('meta', property='og:title'):
                ogt = social_soup.find('meta', property='og:title')
                if ogt and ogt.get('content') and not out.get('title'):
                    out['title'] = ogt['content'].strip()
            if not soup.find('meta', property='og:image'):
                ogi = social_soup.find('meta', property='og:image')
                if ogi and ogi.get('content') and not out.get('image_url'):
                    out['image_url'] = _normalize_image_url(ogi['content'])
            # Keep the richer soup for price parsing too
            soup = social_soup or soup
    except Exception:
        pass

    # TK Maxx: initial HTML is often a thin shell; social/crawler UAs get full OG tags and product markup.
    if 'tkmaxx' in host:
        try:
            plain_len = len(soup.get_text())
            has_og_img = bool(soup.find('meta', property='og:image'))
            if not has_og_img or plain_len < 1200:
                social_soup = _do_fetch(
                    user_agent='facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)',
                    timeout=25,
                )
                slen = len(social_soup.get_text())
                if social_soup.find('meta', property='og:image') or slen > plain_len + 300:
                    soup = social_soup
            if len(soup.get_text()) < 800:
                bot_soup = _do_fetch(
                    user_agent='Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)',
                    timeout=25,
                )
                if len(bot_soup.get_text()) > len(soup.get_text()) + 200:
                    soup = bot_soup
        except Exception:
            pass

    # Open Graph / generic meta
    og_title = soup.find('meta', property='og:title')
    if og_title and og_title.get('content'):
        out['title'] = og_title['content'].strip()
    if 'wayfair' in host and out.get('title'):
        cleaned = _wayfair_clean_title(out['title'])
        if cleaned:
            out['title'] = cleaned
    og_image = soup.find('meta', property='og:image')
    if og_image and og_image.get('content'):
        out['image_url'] = _normalize_image_url(og_image['content'])

    # Generic image fallback when og:image is missing
    if not out.get('image_url'):
        fallback_meta = (
            soup.find('meta', property='og:image:secure_url')
            or soup.find('meta', attrs={'name': 'twitter:image'})
            or soup.find('meta', attrs={'name': 'twitter:image:src'})
        )
        if fallback_meta and fallback_meta.get('content'):
            out['image_url'] = _normalize_image_url(fallback_meta['content'])

    if 'tkmaxx' in host and not out.get('image_url'):
        tx_img = _tkmaxx_image_from_soup(soup)
        if tx_img:
            out['image_url'] = _normalize_image_url(tx_img)

    if 'wayfair' in host and not out.get('image_url'):
        wf_img = _wayfair_primary_image_from_soup(soup, url)
        if wf_img:
            out['image_url'] = _normalize_image_url(wf_img)

    # Amazon-specific fallback for pages where og/twitter image is absent or blocked
    if 'amazon.' in host and not out.get('image_url'):
        amazon_image = _amazon_image_from_soup(soup)
        if amazon_image:
            out['image_url'] = _normalize_image_url(amazon_image)
    # Some Amazon pages return a "continue shopping" shell for normal UAs.
    # A social-crawler UA frequently exposes og:image reliably.
    if 'amazon.' in host and not out.get('image_url'):
        try:
            social_soup = _do_fetch(
                user_agent='facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)'
            )
            social_og = social_soup.find('meta', property='og:image')
            if social_og and social_og.get('content'):
                out['image_url'] = _normalize_image_url(social_og['content'])
            if not out.get('image_url'):
                social_fallback = (
                    social_soup.find('meta', property='og:image:secure_url')
                    or social_soup.find('meta', attrs={'name': 'twitter:image'})
                    or social_soup.find('meta', attrs={'name': 'twitter:image:src'})
                )
                if social_fallback and social_fallback.get('content'):
                    out['image_url'] = _normalize_image_url(social_fallback['content'])
            if not out.get('image_url'):
                social_amazon_image = _amazon_image_from_soup(social_soup)
                if social_amazon_image:
                    out['image_url'] = _normalize_image_url(social_amazon_image)
        except Exception:
            pass

    if 'wayfair' in host and not out.get('image_url'):
        try:
            social_soup = _do_fetch(
                user_agent='facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)'
            )
            social_og = social_soup.find('meta', property='og:image')
            if social_og and social_og.get('content'):
                out['image_url'] = _normalize_image_url(social_og['content'])
            if not out.get('image_url'):
                social_fallback = (
                    social_soup.find('meta', property='og:image:secure_url')
                    or social_soup.find('meta', attrs={'name': 'twitter:image'})
                    or social_soup.find('meta', attrs={'name': 'twitter:image:src'})
                )
                if social_fallback and social_fallback.get('content'):
                    out['image_url'] = _normalize_image_url(social_fallback['content'])
        except Exception:
            pass

    if 'tkmaxx' in host and not out.get('image_url'):
        try:
            social_soup = _do_fetch(
                user_agent='facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)',
                timeout=25,
            )
            social_og = social_soup.find('meta', property='og:image')
            if social_og and social_og.get('content'):
                out['image_url'] = _normalize_image_url(social_og['content'])
            if not out.get('image_url'):
                tx_img = _tkmaxx_image_from_soup(social_soup)
                if tx_img:
                    out['image_url'] = _normalize_image_url(tx_img)
        except Exception:
            pass

    # Price: site-specific and fallback regex
    price = None
    if 'wayfair' in host:
        price = _wayfair_extract_price(soup)
    if price is None and ('hulalahome.uk' in host or 'hulala' in url.lower()):
        price = _hulalahome_extract_price(soup)
    if price is None and ('made.com' in host or 'made' in host):
        price = _made_extract_price(soup)
    if price is None and 'tkmaxx' in host:
        price = _tkmaxx_extract_price(soup)
    if 'carousell' in url.lower():
        try:
            # Carousell uses JSON-LD or meta tags for price
            for script in soup.find_all('script', type='application/ld+json'):
                if script.string and '"price"' in script.string:
                    try:
                        data = json.loads(script.string)
                        if isinstance(data, dict) and 'offers' in data:
                            offers = data['offers']
                            if isinstance(offers, dict) and 'price' in offers:
                                price_raw = offers.get('price', '')
                                # Convert HK$ to GBP by dividing by 10
                                try:
                                    price_num = float(str(price_raw).replace(',', '').replace('HK$', '').replace('$', '').strip())
                                    price = f"£{price_num / 10:.2f}".replace('.00', '')
                                except (ValueError, AttributeError):
                                    price = str(price_raw)
                            elif isinstance(offers, list) and offers and 'price' in offers[0]:
                                price_raw = offers[0]['price']
                                try:
                                    price_num = float(str(price_raw).replace(',', '').replace('HK$', '').replace('$', '').strip())
                                    price = f"£{price_num / 10:.2f}".replace('.00', '')
                                except (ValueError, AttributeError):
                                    price = str(price_raw)
                        if price:
                            break
                    except Exception:
                        continue
            # Fallback: look for price in text (HK$ or HKD format)
            if not price:
                text = soup.get_text()
                # Try HK$ format first
                m = re.search(r'HK\$\s*([\d,]+)(?:\.(\d{2}))?', text, re.I)
                if m:
                    whole_part = m.group(1).replace(',', '')
                    dec_part = m.group(2) or '0'
                    try:
                        price_num = float(whole_part + '.' + dec_part)
                        # Convert HK$ to GBP by dividing by 10
                        price = f"£{price_num / 10:.2f}".replace('.00', '')
                    except ValueError:
                        price = m.group(0).strip()
                # Fallback to regular currency symbols (but still convert if it's from Carousell)
                if not price:
                    m = re.search(r'[£$]\s*([\d,]+)(?:\.(\d{2}))?', text)
                    if m:
                        whole_part = m.group(1).replace(',', '')
                        dec_part = m.group(2) or '0'
                        try:
                            price_num = float(whole_part + '.' + dec_part)
                            # Convert HK$ to GBP by dividing by 10
                            price = f"£{price_num / 10:.2f}".replace('.00', '')
                        except ValueError:
                            price = m.group(0).strip()
        except Exception:
            pass
    if not price and 'gumtree' in url.lower():
        try:
            for script in soup.find_all('script', type='application/ld+json'):
                if script.string and '"price"' in script.string:
                    data = json.loads(script.string)
                    if isinstance(data, dict) and 'offers' in data:
                        offers = data['offers']
                        if isinstance(offers, dict) and 'price' in offers:
                            price = str(offers.get('price', ''))
                        elif isinstance(offers, list) and offers and 'price' in offers[0]:
                            price = str(offers[0]['price'])
                    if price:
                        break
            if not price:
                text = soup.get_text()
                m = re.search(r'£\s*[\d,]+(?:\.\d{2})?', text)
                if m:
                    price = m.group(0).strip()
        except Exception:
            pass
    if not price and 'amazon' in url.lower():
        try:
            for script in soup.find_all('script', type='application/ld+json'):
                if script.string and 'price' in script.string.lower():
                    data = json.loads(script.string)
                    if isinstance(data, dict) and data.get('@type') == 'Product' and 'offers' in data:
                        off = data['offers']
                        if isinstance(off, dict) and 'price' in off:
                            price = str(off.get('price', ''))
                        elif isinstance(off, list) and off and 'price' in off[0]:
                            price = str(off[0]['price'])
                    if price:
                        break
            if not price:
                text = soup.get_text()
                m = re.search(r'£\s*[\d,]+(?:\.\d{2})?', text)
                if m:
                    price = m.group(0).strip()
        except Exception:
            pass
    # Habitat: JSON-LD Product/offers or £ regex
    if not price and 'habitat' in url.lower():
        try:
            for script in soup.find_all('script', type='application/ld+json'):
                if not script.string:
                    continue
                try:
                    data = json.loads(script.string)
                except Exception:
                    continue
                if isinstance(data, dict) and data.get('@type') == 'Product':
                    off = data.get('offers')
                    if isinstance(off, dict) and 'price' in off:
                        pv = off.get('price')
                        if pv is not None:
                            price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                            break
                    if isinstance(off, list) and off and 'price' in off[0]:
                        pv = off[0].get('price')
                        if pv is not None:
                            price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                            break
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and item.get('@type') == 'Product' and 'offers' in item:
                            off = item['offers']
                            if isinstance(off, dict) and 'price' in off:
                                pv = off.get('price')
                                if pv is not None:
                                    price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                                    break
                if price:
                    break
            if not price:
                text = soup.get_text()
                m = re.search(r'£\s*[\d,]+(?:\.\d{2})?', text)
                if m:
                    price = m.group(0).strip()
        except Exception:
            pass
    # IKEA: JSON-LD Product/offers or "Price £ 119" / £119 in page
    if not price and 'ikea' in url.lower():
        try:
            for script in soup.find_all('script', type='application/ld+json'):
                if not script.string:
                    continue
                try:
                    data = json.loads(script.string)
                except Exception:
                    continue
                if isinstance(data, dict) and data.get('@type') == 'Product':
                    off = data.get('offers')
                    if isinstance(off, dict) and 'price' in off:
                        pv = off.get('price')
                        if pv is not None:
                            price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                            break
                    if isinstance(off, list) and off and 'price' in off[0]:
                        pv = off[0].get('price')
                        if pv is not None:
                            price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                            break
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and item.get('@type') == 'Product' and 'offers' in item:
                            off = item['offers']
                            if isinstance(off, dict) and 'price' in off:
                                pv = off.get('price')
                                if pv is not None:
                                    price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                                    break
                if price:
                    break
            if not price:
                text = soup.get_text()
                # IKEA often shows "Price £ 119" or "£119"
                m = re.search(r'£\s*[\d,]+(?:\.\d{2})?', text)
                if m:
                    price = m.group(0).strip()
        except Exception:
            pass
    # Dunelm: JSON-LD first; then avoid "Free delivery over £60" by taking best product-price candidate
    if not price and 'dunelm' in url.lower():
        try:
            for script in soup.find_all('script', type='application/ld+json'):
                if not script.string:
                    continue
                try:
                    data = json.loads(script.string)
                except Exception:
                    continue
                if isinstance(data, dict) and data.get('@type') == 'Product':
                    off = data.get('offers')
                    if isinstance(off, dict) and 'price' in off:
                        pv = off.get('price')
                        if pv is not None:
                            price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                            break
                    if isinstance(off, list) and off and 'price' in off[0]:
                        pv = off[0].get('price')
                        if pv is not None:
                            price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                            break
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and item.get('@type') == 'Product' and 'offers' in item:
                            off = item['offers']
                            if isinstance(off, dict) and 'price' in off:
                                pv = off.get('price')
                                if pv is not None:
                                    price = '£' + str(pv) if not str(pv).startswith('£') else str(pv)
                                    break
                if price:
                    break
            if not price:
                text = soup.get_text()
                # Page has "Free Standard Delivery Over £60" and "£250 gift card" before product price £199
                all_m = list(re.finditer(r'£\s*([\d,]+)(?:\.(\d{2}))?', text))
                candidates = []
                skip_vals = {60, 250}  # delivery threshold, gift card
                for m in all_m:
                    whole = (m.group(1) or '').replace(',', '')
                    dec = m.group(2) or '00'
                    try:
                        val = float(whole + '.' + dec)
                        if 80 <= val <= 5000 and val not in skip_vals:
                            candidates.append((val, m.group(0).strip()))
                    except ValueError:
                        pass
                if candidates:
                    best = max(candidates, key=lambda x: x[0])
                    price = best[1]
        except Exception:
            pass
    # Southgate Auction Rooms: guide price range on lot pages
    if not price and 'southgateauctionrooms.com' in host:
        try:
            out['website_name'] = out.get('website_name') or 'Southgate Auction Rooms'
            if not out.get('category'):
                out['category'] = 'Auction'
            h1 = soup.find('h1')
            if h1 and h1.get_text(strip=True):
                out['title'] = h1.get_text(strip=True)
            text = soup.get_text(' ', strip=True)
            price = _auction_gbp_estimate_from_text(text)
            if not price:
                m = re.search(r'Guide price:\s*(£[^\n|]+)', text, re.I)
                if m:
                    price = m.group(1).strip()
            if not out.get('image_url'):
                for img in soup.find_all('img', src=True):
                    src = (img.get('src') or '').strip()
                    if not src or 'ajax-loader' in src or 'logo' in src.lower():
                        continue
                    if '/wp-content/uploads/' in src:
                        out['image_url'] = _normalize_image_url(src)
                        break
        except Exception:
            pass
    # The Saleroom (e.g. Southgate Auction Rooms online catalogue)
    if 'the-saleroom.com' in host or host.endswith('saleroom.com'):
        try:
            if not out.get('category'):
                out['category'] = 'Auction'
            if 'southgate' in url.lower():
                out['website_name'] = 'Southgate Auction Rooms (The Saleroom)'
            else:
                out['website_name'] = out.get('website_name') or 'The Saleroom'
            h1 = soup.find('h1')
            if h1 and h1.get_text(strip=True):
                out['title'] = h1.get_text(strip=True)
            text = soup.get_text(' ', strip=True)
            if not price:
                price = _auction_gbp_estimate_from_text(text)
            if not price:
                for script in soup.find_all('script', type='application/ld+json'):
                    if not script.string:
                        continue
                    try:
                        data = json.loads(script.string)
                    except Exception:
                        continue
                    nodes = data if isinstance(data, list) else [data]
                    for node in nodes:
                        if not isinstance(node, dict):
                            continue
                        if node.get('@type') == 'Product' and node.get('name') and not out.get('title'):
                            out['title'] = str(node['name']).strip()
                        off = node.get('offers')
                        if isinstance(off, dict):
                            low = off.get('lowPrice') or off.get('price')
                            high = off.get('highPrice') or low
                            if low is not None:
                                price = f'£{low} – £{high}' if high and str(high) != str(low) else f'£{low}'
                                break
                    if price:
                        break
            if not out.get('image_url'):
                for img in soup.find_all('img'):
                    src = (img.get('src') or img.get('data-src') or img.get('data-lazy-src') or '').strip()
                    if not src or 'logo' in src.lower() or 'ajax-loader' in src:
                        continue
                    if any(
                        token in src.lower()
                        for token in ('bidspotter', 'saleroom', 'lot-image', 'cloudfront', '/lots/')
                    ):
                        out['image_url'] = _normalize_image_url(src)
                        break
        except Exception:
            pass
    # Etsy listings
    if 'etsy.com' in host:
        try:
            out['website_name'] = out.get('website_name') or 'Etsy'
            if not out.get('category'):
                out['category'] = 'Baby'
            h1 = soup.find('h1')
            if h1 and h1.get_text(strip=True):
                out['title'] = h1.get_text(strip=True)
            if not price:
                price = _price_from_json_ld_scripts(soup)
            if not price:
                text = soup.get_text(' ', strip=True)
                m = re.search(r'(?:Price:|Now)\s*£\s*([\d,]+(?:\.\d{2})?)', text, re.I)
                if m:
                    price = '£' + m.group(1)
            if not out.get('image_url'):
                for img in soup.find_all('img'):
                    src = (img.get('src') or img.get('data-src') or '').strip()
                    if src and ('etsystatic' in src or 'etsyimg' in src):
                        out['image_url'] = _normalize_image_url(src)
                        break
        except Exception:
            pass
    # Temu product pages (gallery image often only in URL query or inline JSON)
    if 'temu.com' in host:
        try:
            out['website_name'] = out.get('website_name') or 'Temu'
            if not out.get('title'):
                title_from_path = _temu_title_from_path(urlparse(url).path)
                if title_from_path:
                    out['title'] = title_from_path
            if not out.get('title'):
                og_t = soup.find('meta', property='og:title')
                if og_t and og_t.get('content'):
                    out['title'] = og_t['content'].strip()
            if not price:
                price = _price_from_json_ld_scripts(soup)
            if not price and out.get('price'):
                price = out['price']
            if not price:
                text = soup.get_text(' ', strip=True)
                m = re.search(r'£\s*([\d,]+(?:\.\d{2})?)', text)
                if m:
                    price = '£' + m.group(1)
            if not out.get('image_url'):
                og_img = soup.find('meta', property='og:image')
                if og_img and og_img.get('content') and 'kwcdn' in og_img['content']:
                    out['image_url'] = _normalize_image_url(og_img['content'])
            if not out.get('image_url'):
                for img in soup.find_all('img'):
                    src = (img.get('src') or img.get('data-src') or img.get('data-original') or '').strip()
                    if src and 'kwcdn.com' in src and 'logo' not in src.lower():
                        out['image_url'] = _normalize_image_url(src)
                        break
            if not out.get('image_url'):
                html_img = _temu_images_from_html(str(soup))
                if html_img:
                    out['image_url'] = html_img
            if not out.get('image_url'):
                for key, val in _temu_preview_from_url(url).items():
                    if key == 'image_url' and val:
                        out['image_url'] = val
                        break
        except Exception:
            pass
    if not price:
        try:
            text = soup.get_text()
            m = re.search(r'[£$]\s*[\d,]+(?:\.\d{2})?', text)
            if m:
                price = m.group(0).strip()
        except Exception:
            pass
    if price:
        out['price'] = price

    return out


def _coerce_bool(value, default=False):
    """Coerce common JSON boolean representations safely."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'y', 'on'}
    return default


@app.route('/api/products/preview')
def product_preview():
    """GET ?url=... - fetch link and return title, image_url, website_name, price. Always returns 200 with at least URL-derived title/website_name when possible."""
    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url is required'}), 400
    if not url.startswith(('http://', 'https://')):
        return jsonify({'error': 'Invalid URL'}), 400
    data = _fetch_product_preview(url)
    if not data:
        # Last resort: only from URL
        data = {
            'title': _title_from_url(url) or 'Product',
            'website_name': _website_name_from_url(url),
        }
    return jsonify(data), 200


PRESENT_PRODUCT_TAG = 'present'
BABY_PRODUCT_TAG = 'baby'


def _product_has_tag(row, tag_name):
    tags = row.get('tags')
    if not isinstance(tags, list):
        return False
    target = str(tag_name).strip().lower()
    return any(str(t).strip().lower() == target for t in tags)


def _is_present_product(row):
    """True if row should appear on the Presents page."""
    if _coerce_bool(row.get('is_present'), default=False):
        return True
    if _product_has_tag(row, PRESENT_PRODUCT_TAG):
        return True
    if (row.get('present_for') or '').strip():
        return True
    return False


def _is_baby_product(row):
    """True if row should appear on the Baby page."""
    if _coerce_bool(row.get('is_baby'), default=False):
        return True
    if _product_has_tag(row, BABY_PRODUCT_TAG):
        return True
    if (row.get('category') or '').strip().lower() == 'baby':
        return True
    return False


def _normalize_product_tags(tags, ensure=None):
    if isinstance(tags, list):
        out = [str(t).strip() for t in tags if str(t).strip()]
    elif isinstance(tags, str):
        out = [t.strip() for t in tags.split(',') if t.strip()]
    else:
        out = []
    if ensure:
        lower = {t.lower() for t in out}
        for tag in ensure:
            if tag.lower() not in lower:
                out.append(tag)
                lower.add(tag.lower())
    return out


@app.route('/api/products')
def get_products():
    """List products from ha_products. Optional query: room=, tag=, category=."""
    if not supabase:
        return jsonify([]), 200
    try:
        query = supabase.table('ha_products').select('*').order('created_at', desc=True)
        room = request.args.get('room', '').strip()
        category = request.args.get('category', '').strip()
        if category:
            query = query.eq('category', category)
        tag = request.args.get('tag', '').strip().lower()
        if tag:
            query = query.overlaps('tags', [tag])
        r = query.execute()
        rows = r.data or []

        if room:
            # Room tabs (e.g. /designs/bathroom/) use generic room names.
            # In the DB we sometimes store more specific variants like "Bathroom 1", "Bedroom 2".
            # Filtering with Supabase `or` + `ilike` can be brittle (encoding/escaping), so do it in Python.
            # Some Highgate rooms also include Muswell Hill-equivalent room names
            # (e.g. Living Room should include MWH "Front Room" products).
            room_aliases = {
                'living room': ['living room', 'front room', 'kitchen'],
            }
            room_l = room.strip().lower()
            prefixes = room_aliases.get(room_l, [room_l])
            def _room_match(v):
                vv = (v or '').strip().lower()
                # Treat specific stored variants (e.g. "Kitchen / Dining", "Bathroom 1") as part of the room tab.
                return any(vv == p or vv.startswith(p) for p in prefixes)
            rows = [row for row in rows if _room_match(row.get('room'))]

        return jsonify(rows), 200
    except Exception as e:
        app.logger.error(f"Error fetching products: {e}")
        return jsonify([]), 200


@app.route('/api/products', methods=['POST'])
def create_product():
    """Create a new product in ha_products."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        link = (data.get('link') or '').strip()
        if not link:
            return jsonify({'error': 'Link is required'}), 400
        tags = data.get('tags')
        if isinstance(tags, list):
            tags = [str(t).strip() for t in tags if str(t).strip()]
        elif isinstance(tags, str):
            tags = [t.strip() for t in tags.split(',') if t.strip()]
        else:
            tags = []
        tag_set_lower = { str(t).strip().lower() for t in tags }
        is_mwh = data.get('is_mwh')
        if is_mwh is None:
            is_mwh = 'mwh' in tag_set_lower
        else:
            is_mwh = bool(is_mwh)
        
        # Auto-detect project: if is_mwh is True or project is explicitly set, use that; otherwise default to Highgate Avenue
        project = data.get('project', '').strip()
        if not project:
            # Auto-detect based on is_mwh flag or referrer
            referrer = request.headers.get('Referer', '')
            if is_mwh or '/muswell-hill/' in referrer:
                project = 'Muswell Hill'
            else:
                project = 'Highgate Avenue'
        
        payload = {
            'link': link,
            'title': (data.get('title') or '').strip() or None,
            'image_url': (data.get('image_url') or '').strip() or None,
            'price': (data.get('price') or '').strip() or None,
            'category': (data.get('category') or '').strip() or None,
            'sub_category': (data.get('sub_category') or '').strip() or None,
            'room': (data.get('room') or '').strip() or None,
            'website_name': (data.get('website_name') or '').strip() or None,
            'tags': tags,
            'is_mwh': is_mwh,
            'project': project or None,
            'bought': _coerce_bool(data.get('bought'), default=False),
            'comment': (data.get('comment') or '').strip() or None,
        }
        present_for = (data.get('present_for') or '').strip()
        if present_for:
            payload['present_for'] = present_for
        if 'is_present' in data:
            payload['is_present'] = _coerce_bool(data.get('is_present'), default=False)
        if 'is_baby' in data:
            payload['is_baby'] = _coerce_bool(data.get('is_baby'), default=False)
        r = supabase.table('ha_products').insert(payload).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f"Error creating product: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/products/<int:product_id>')
def get_product(product_id):
    """Get a single product by id."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        r = supabase.table('ha_products').select('*').eq('id', product_id).execute()
        rows = r.data or []
        if not rows:
            return jsonify({'error': 'Product not found'}), 404
        return jsonify(rows[0]), 200
    except Exception as e:
        app.logger.error(f"Error fetching product: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/products/<int:product_id>', methods=['PATCH'])
def update_product(product_id):
    """Update a product (full edit: link, title, image_url, price, category, room, website_name, tags, is_mwh, bought; or flags bok_likes, x_remove)."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        update_data = {}
        # Flags (Muswell Hill)
        if 'bok_likes' in data:
            update_data['bok_likes'] = bool(data['bok_likes'])
        if 'x_remove' in data:
            update_data['x_remove'] = bool(data['x_remove'])
        if 'is_mwh' in data:
            update_data['is_mwh'] = bool(data['is_mwh'])
            # Auto-update project when is_mwh changes
            if 'project' not in data:
                update_data['project'] = 'Muswell Hill' if bool(data['is_mwh']) else 'Highgate Avenue'
        if 'bought' in data:
            update_data['bought'] = _coerce_bool(data['bought'], default=False)
        if 'project' in data:
            update_data['project'] = (data.get('project') or '').strip() or None
        # Full product fields
        if 'link' in data and (data.get('link') or '').strip():
            update_data['link'] = (data.get('link') or '').strip()
        if 'title' in data:
            update_data['title'] = (data.get('title') or '').strip() or None
        if 'image_url' in data:
            update_data['image_url'] = (data.get('image_url') or '').strip() or None
        if 'price' in data:
            update_data['price'] = (data.get('price') or '').strip() or None
        if 'category' in data:
            update_data['category'] = (data.get('category') or '').strip() or None
        if 'sub_category' in data:
            update_data['sub_category'] = (data.get('sub_category') or '').strip() or None
        if 'room' in data:
            update_data['room'] = (data.get('room') or '').strip() or None
        if 'website_name' in data:
            update_data['website_name'] = (data.get('website_name') or '').strip() or None
        if 'comment' in data:
            update_data['comment'] = (data.get('comment') or '').strip() or None
        if 'present_for' in data:
            update_data['present_for'] = (data.get('present_for') or '').strip() or None
        if 'is_present' in data:
            update_data['is_present'] = _coerce_bool(data.get('is_present'), default=False)
        elif 'present_for' in data:
            update_data['is_present'] = True
        if 'is_baby' in data:
            update_data['is_baby'] = _coerce_bool(data.get('is_baby'), default=False)
        elif 'sub_category' in data and (data.get('category') or '').strip().lower() == 'baby':
            update_data['is_baby'] = True
        if 'tags' in data:
            ensure_present = update_data.get('is_present') or 'present_for' in data
            update_data['tags'] = _normalize_product_tags(
                data['tags'],
                ensure=[PRESENT_PRODUCT_TAG] if ensure_present else None,
            )
        if not update_data:
            return jsonify({'error': 'No fields to update'}), 400
        r = supabase.table('ha_products').update(update_data).eq('id', product_id).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else update_data), 200
    except Exception as e:
        app.logger.error(f"Error updating product: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/products/<int:product_id>', methods=['DELETE'])
def delete_product(product_id):
    """Delete a product."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_products').delete().eq('id', product_id).execute()
        return '', 204
    except Exception as e:
        app.logger.error(f"Error deleting product: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/presents')
def get_presents():
    """Products with is_present=true. Optional query: person=, category=, source= (website_name)."""
    if not supabase:
        return jsonify([]), 200
    try:
        try:
            r = supabase.table('ha_products').select('*').eq('is_present', True).order('created_at', desc=True).execute()
            rows = r.data or []
        except Exception as col_err:
            app.logger.info(f"Presents is_present query failed ({col_err}), using legacy filter")
            r = supabase.table('ha_products').select('*').order('created_at', desc=True).execute()
            rows = [row for row in (r.data or []) if _is_present_product(row)]
        person = (request.args.get('person') or '').strip()
        category = (request.args.get('category') or '').strip()
        source = (request.args.get('source') or '').strip()
        if person:
            if person == '(Unassigned)':
                rows = [row for row in rows if not (row.get('present_for') or '').strip()]
            else:
                rows = [row for row in rows if (row.get('present_for') or '').strip() == person]
        if category:
            rows = [row for row in rows if (row.get('category') or '').strip() == category]
        if source:
            if source == '(No shop)':
                rows = [row for row in rows if not (row.get('website_name') or '').strip()]
            else:
                rows = [row for row in rows if (row.get('website_name') or '').strip() == source]
        return jsonify(rows), 200
    except Exception as e:
        app.logger.error(f"Error fetching presents: {e}")
        return jsonify([]), 200


@app.route('/api/presents', methods=['POST'])
def create_present():
    """Create a ha_products row with is_present=true (same fields as products + present_for)."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        link = (data.get('link') or '').strip()
        if not link:
            return jsonify({'error': 'Link is required'}), 400
        tags = _normalize_product_tags(data.get('tags'), ensure=[PRESENT_PRODUCT_TAG])
        category = (data.get('category') or '').strip() or None
        if not category and (
            'southgateauctionrooms.com' in link.lower()
            or 'the-saleroom.com' in link.lower()
        ):
            category = 'Auction'
        payload = {
            'link': link,
            'title': (data.get('title') or '').strip() or None,
            'image_url': (data.get('image_url') or '').strip() or None,
            'price': (data.get('price') or '').strip() or None,
            'category': category,
            'sub_category': (data.get('sub_category') or '').strip() or None,
            'room': (data.get('room') or '').strip() or None,
            'website_name': (data.get('website_name') or '').strip() or None,
            'tags': tags,
            'is_mwh': False,
            'is_present': _coerce_bool(data.get('is_present'), default=True),
            'project': 'Highgate Avenue',
            'bought': _coerce_bool(data.get('bought'), default=False),
            'comment': (data.get('comment') or '').strip() or None,
            'present_for': (data.get('present_for') or '').strip() or None,
        }
        try:
            r = supabase.table('ha_products').insert(payload).execute()
        except Exception as insert_err:
            if 'is_present' in str(insert_err).lower() or 'PGRST' in str(insert_err):
                payload.pop('is_present', None)
                r = supabase.table('ha_products').insert(payload).execute()
            else:
                raise
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f"Error creating present: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/baby-products')
def get_baby_products():
    """Baby products (is_baby). Optional query: type= (sub_category), source=, room=."""
    if not supabase:
        return jsonify([]), 200
    try:
        try:
            r = supabase.table('ha_products').select('*').eq('is_baby', True).order('created_at', desc=True).execute()
            rows = r.data or []
        except Exception as col_err:
            app.logger.info(f'Baby is_baby query failed ({col_err}), using legacy filter')
            r = supabase.table('ha_products').select('*').order('created_at', desc=True).execute()
            rows = [row for row in (r.data or []) if _is_baby_product(row)]
        baby_type = (request.args.get('type') or request.args.get('sub_category') or '').strip()
        source = (request.args.get('source') or '').strip()
        room = (request.args.get('room') or '').strip()
        if baby_type:
            if baby_type == '(Uncategorised)':
                rows = [row for row in rows if not (row.get('sub_category') or '').strip()]
            else:
                rows = [row for row in rows if (row.get('sub_category') or '').strip() == baby_type]
        if source:
            if source == '(No shop)':
                rows = [row for row in rows if not (row.get('website_name') or '').strip()]
            else:
                rows = [row for row in rows if (row.get('website_name') or '').strip() == source]
        if room:
            if room == '(No room)':
                rows = [row for row in rows if not (row.get('room') or '').strip()]
            else:
                rl = room.lower()
                rows = [row for row in rows if (row.get('room') or '').strip().lower() == rl]
        return jsonify(rows), 200
    except Exception as e:
        app.logger.error(f"Error fetching baby products: {e}")
        return jsonify([]), 200


@app.route('/api/baby-products', methods=['POST'])
def create_baby_product():
    """Create a ha_products row for the Baby page."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        link = (data.get('link') or '').strip()
        if not link:
            return jsonify({'error': 'Link is required'}), 400
        tags = _normalize_product_tags(data.get('tags'), ensure=[BABY_PRODUCT_TAG])
        sub_category = (data.get('sub_category') or '').strip() or None
        payload = {
            'link': link,
            'title': (data.get('title') or '').strip() or None,
            'image_url': (data.get('image_url') or '').strip() or None,
            'price': (data.get('price') or '').strip() or None,
            'category': 'Baby',
            'sub_category': sub_category,
            'room': (data.get('room') or '').strip() or None,
            'website_name': (data.get('website_name') or '').strip() or None,
            'tags': tags,
            'is_mwh': _coerce_bool(data.get('is_mwh'), default=False),
            'is_baby': _coerce_bool(data.get('is_baby'), default=True),
            'is_present': _coerce_bool(data.get('is_present'), default=False),
            'project': (data.get('project') or '').strip() or 'Highgate Avenue',
            'bought': _coerce_bool(data.get('bought'), default=False),
            'comment': (data.get('comment') or '').strip() or None,
        }
        present_for = (data.get('present_for') or '').strip()
        if present_for:
            payload['present_for'] = present_for
        try:
            r = supabase.table('ha_products').insert(payload).execute()
        except Exception as insert_err:
            if 'is_baby' in str(insert_err).lower() or 'PGRST' in str(insert_err):
                payload.pop('is_baby', None)
                r = supabase.table('ha_products').insert(payload).execute()
            else:
                raise
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f"Error creating baby product: {e}")
        return jsonify({'error': str(e)}), 500


def _muswell_hill_product_match(row):
    """True if row belongs on Muswell Hill products: is_mwh, tag mwh, or project Muswell Hill."""
    if _coerce_bool(row.get('is_mwh'), default=False):
        return True
    tags = row.get('tags')
    if isinstance(tags, list):
        tag_set = { str(t).strip().lower() for t in tags }
        if 'mwh' in tag_set:
            return True
    elif tags and 'mwh' in str(tags).lower():
        return True
    project = (row.get('project') or '').strip().lower()
    if project == 'muswell hill':
        return True
    return False

def _hk_product_match(row):
    """True if row is HK only: tags contains hk OR category is HK."""
    # Check category first
    category = (row.get('category') or '').strip()
    if category.lower() == 'hk':
        return True
    # Check tags
    tags = row.get('tags')
    if isinstance(tags, list):
        tag_set = { str(t).strip().lower() for t in tags }
        if 'hk' in tag_set:
            return True
    elif tags and 'hk' in str(tags).lower():
        return True
    return False


@app.route('/api/muswell-hill-products')
def get_muswell_hill_products():
    """Products for Muswell Hill: MWH only (is_mwh true or tag mwh). Optional ?room=kitchen filters to that room."""
    if not supabase:
        return jsonify([]), 200
    room_filter = (request.args.get('room') or '').strip().lower()
    try:
        # 1) Try RPC when available. If it returns [], still use Python path below: RPC SQL may be
        #    older than app logic (e.g. missing project=muswell hill), or RLS may differ.
        try:
            r = supabase.rpc('get_muswell_hill_products').execute()
            if r and getattr(r, 'data', None) is not None:
                out = list(r.data) if isinstance(r.data, list) else []
                if room_filter:
                    out = [row for row in out if (row.get('room') or '').strip().lower() == room_filter]
                if len(out) > 0:
                    return jsonify(out), 200
        except Exception as e:
            app.logger.info(f"Muswell Hill RPC not available: {e}, using fetch-all filter")
        # 2) Fallback: fetch all products, filter in Python (canonical filter for this app)
        r = supabase.table('ha_products').select('*').execute()
        all_rows = (r.data or []) if (r and hasattr(r, 'data')) else []
        if not isinstance(all_rows, list):
            all_rows = []
        out = [row for row in all_rows if _muswell_hill_product_match(row)]
        if room_filter:
            out = [row for row in out if (row.get('room') or '').strip().lower() == room_filter]
        out.sort(key=lambda row: (row.get('created_at') or ''), reverse=True)
        return jsonify(out), 200
    except Exception as e:
        app.logger.error(f"Error fetching Muswell Hill products: {e}")
        return jsonify([]), 200


@app.route('/api/hk-products')
def get_hk_products():
    """Products for HK: HK only (tag hk OR category HK). Optional ?room=kitchen filters to that room."""
    if not supabase:
        return jsonify([]), 200
    room_filter = (request.args.get('room') or '').strip().lower()
    try:
        # Fetch all products, filter in Python for HK tag
        r = supabase.table('ha_products').select('*').execute()
        all_rows = (r.data or []) if (r and hasattr(r, 'data')) else []
        if not isinstance(all_rows, list):
            all_rows = []
        out = [row for row in all_rows if _hk_product_match(row)]
        if room_filter:
            out = [row for row in out if (row.get('room') or '').strip().lower() == room_filter]
        out.sort(key=lambda row: (row.get('created_at') or ''), reverse=True)
        return jsonify(out), 200
    except Exception as e:
        app.logger.error(f"Error fetching HK products: {e}")
        return jsonify([]), 200


@app.route('/api/muswell-hill-images/<room_slug>')
def get_muswell_hill_images(room_slug):
    if room_slug not in MUSWELL_HILL_ROOMS:
        return jsonify([]), 200
    try:
        if not gcp_storage_client:
            return jsonify([]), 200
        prefix = MUSWELL_HILL_ROOMS[room_slug]['prefix']
        bucket = gcp_storage_client.bucket(MUSWELL_HILL_BUCKET)
        blobs = list(bucket.list_blobs(prefix=prefix))
        base_url = f"https://storage.googleapis.com/{MUSWELL_HILL_BUCKET}"
        images = []
        for b in blobs:
            if b.name.endswith('/'):
                continue
            name = b.name.split('/')[-1]
            images.append({'name': name, 'url': f"{base_url}/{b.name}"})
        return jsonify(images), 200
    except Exception as e:
        app.logger.error(f"Error listing Muswell Hill images: {e}")
        return jsonify([]), 200


# --------- Room Pinterest board & ideas (prototype: Kitchen) ---------
@app.route('/api/room-pinterest', methods=['GET', 'PUT', 'POST'])
def room_pinterest():
    """GET ?room=kitchen → { board_url }; PUT/POST { room, board_url } → set."""
    if request.method == 'GET':
        room = (request.args.get('room') or '').strip().lower()
        if not room:
            return jsonify({}), 200
        if not supabase:
            return jsonify({}), 200
        try:
            r = supabase.table('ha_room_pinterest').select('board_url').eq('room_slug', room).execute()
            row = (r.data or [None])[0]
            return jsonify({'board_url': row.get('board_url')} if row else {}), 200
        except Exception as e:
            app.logger.error(f"Error fetching room Pinterest: {e}")
            return jsonify({}), 200
    # PUT / POST
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        room = (data.get('room') or '').strip().lower()
        board_url = (data.get('board_url') or '').strip()
        if not room:
            return jsonify({'error': 'room is required'}), 400
        if not board_url:
            return jsonify({'error': 'board_url is required'}), 400
        payload = {'room_slug': room, 'board_url': board_url, 'updated_at': datetime.utcnow().isoformat()}
        supabase.table('ha_room_pinterest').upsert(payload, on_conflict='room_slug').execute()
        return jsonify({'room': room, 'board_url': board_url}), 200
    except Exception as e:
        app.logger.error(f"Error setting room Pinterest: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/room-ideas')
def get_room_ideas():
    """GET ?room=kitchen – list ideas for that room."""
    room = (request.args.get('room') or '').strip()
    if not room:
        return jsonify([]), 200
    if not supabase:
        return jsonify([]), 200
    try:
        r = supabase.table('ha_room_ideas').select('*').eq('room', room).order('created_at', desc=True).execute()
        return jsonify(r.data or []), 200
    except Exception as e:
        app.logger.error(f"Error fetching room ideas: {e}")
        return jsonify([]), 200


@app.route('/api/room-ideas', methods=['POST'])
def create_room_idea():
    """POST { room, idea, image_url?, tags? } – add an idea."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        idea = (data.get('idea') or '').strip()
        room = (data.get('room') or '').strip()
        if not idea:
            return jsonify({'error': 'idea is required'}), 400
        if not room:
            return jsonify({'error': 'room is required'}), 400
        tags = data.get('tags')
        if isinstance(tags, list):
            tags = [str(t).strip() for t in tags if str(t).strip()]
        elif isinstance(tags, str):
            tags = [t.strip() for t in tags.split(',') if t.strip()]
        else:
            tags = []
        
        # Auto-detect project based on referrer or room slug pattern
        project = data.get('project', '').strip()
        if not project:
            referrer = request.headers.get('Referer', '')
            # Check if referrer contains muswell-hill
            if '/muswell-hill/' in referrer:
                project = 'Muswell Hill'
            else:
                # Default to Highgate Avenue for all other routes
                project = 'Highgate Avenue'
        
        payload = {
            'room': room,
            'idea': idea,
            'image_url': (data.get('image_url') or '').strip() or None,
            'tags': tags,
            'project': project or None,
        }
        r = supabase.table('ha_room_ideas').insert(payload).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f"Error creating room idea: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/room-ideas/<int:idea_id>', methods=['PUT', 'PATCH'])
def update_room_idea(idea_id):
    """Update a room idea by id."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        update_data = {}
        
        if 'idea' in data:
            update_data['idea'] = (data.get('idea') or '').strip()
        if 'image_url' in data:
            update_data['image_url'] = (data.get('image_url') or '').strip() or None
        if 'tags' in data:
            tags = data.get('tags')
            if isinstance(tags, list):
                update_data['tags'] = [str(t).strip() for t in tags if str(t).strip()]
            elif isinstance(tags, str):
                update_data['tags'] = [t.strip() for t in tags.split(',') if t.strip()]
            else:
                update_data['tags'] = []
        if 'project' in data:
            update_data['project'] = (data.get('project') or '').strip() or None
        
        if not update_data:
            return jsonify({'error': 'No fields to update'}), 400
        
        r = supabase.table('ha_room_ideas').update(update_data).eq('id', idea_id).execute()
        rows = r.data or []
        if not rows:
            return jsonify({'error': 'Idea not found'}), 404
        return jsonify(rows[0]), 200
    except Exception as e:
        app.logger.error(f"Error updating room idea: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/room-ideas/<int:idea_id>', methods=['DELETE'])
def delete_room_idea(idea_id):
    """Delete an idea by id."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_room_ideas').delete().eq('id', idea_id).execute()
        return '', 204
    except Exception as e:
        app.logger.error(f"Error deleting room idea: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/image/<path:image_path>')
def serve_gcp_image(image_path):
    try:
        if not gcp_storage_client:
            return jsonify({'error': 'GCP Storage not configured'}), 500
        bucket_name = GCP_BUCKET_NAME
        if 'highgate-avenue-designs' in image_path or image_path.startswith('designs/'):
            bucket_name = 'highgate-avenue-designs'
            if image_path.startswith('designs/'):
                image_path = image_path.replace('designs/', '', 1)
        bucket = gcp_storage_client.bucket(bucket_name)
        blob = bucket.blob(image_path)
        if not blob.exists():
            return jsonify({'error': 'Image not found'}), 404
        image_data = blob.download_as_bytes()
        content_type = blob.content_type or 'image/png'
        from flask import Response
        return Response(
            image_data,
            mimetype=content_type,
            headers={
                'Cache-Control': 'public, max-age=3600',
                'Content-Disposition': f'inline; filename="{blob.name}"'
            }
        )
    except Exception as e:
        app.logger.error(f"Error serving image: {str(e)}")
        return jsonify({'error': str(e)}), 500


# ---------- Events (ha_events) ----------

EVENT_TYPES = {'concert', 'comedy', 'theatre', 'festival', 'appointment', 'other'}
EVENT_STATUSES = {'idea', 'booked', 'attended', 'cancelled'}
EVENT_ATTENDANCE = {'going', 'want_to_go'}


def _normalise_tags(value):
    if isinstance(value, list):
        return [str(t).strip() for t in value if str(t).strip()]
    if isinstance(value, str):
        return [t.strip() for t in value.split(',') if t.strip()]
    return []


def _coords_from_map_link(url):
    """Best-effort extraction of (lat, lng) from a Google/Apple Maps URL.
    Returns (None, None) if no valid coords are found.
    Short URLs (goo.gl/maps, maps.app.goo.gl) cannot be resolved without
    an HTTP redirect; users should fall back to manual lat/lng entry."""
    import re
    if not url:
        return None, None
    url = str(url).strip()
    if not url:
        return None, None
    patterns = [
        # /@lat,lng,zoom in /maps/place/.../@... or /maps/@...
        r'/@(-?\d+\.\d+),(-?\d+\.\d+)',
        # !3dlat!4dlng – Google sometimes includes the place's exact coords here
        r'!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)',
        # ?q=lat,lng or &q=lat,lng or ?ll=... or &ll=... or ?destination=...
        r'[?&](?:q|ll|destination|center)=(-?\d+\.\d+),(-?\d+\.\d+)',
        # Fallback: any "lat,lng" pair in the path or query
        r'(-?\d{1,2}\.\d{3,}),\s*(-?\d{1,3}\.\d{3,})',
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if not m:
            continue
        try:
            lat = float(m.group(1))
            lng = float(m.group(2))
        except (TypeError, ValueError):
            continue
        if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
            return lat, lng
    return None, None


def _resolve_coords(data, existing=None):
    """Decide what to write for latitude/longitude/map_link based on incoming data.
    - If lat/lng provided explicitly, use them.
    - Else if map_link provided, try to parse coords from it.
    - existing (dict) is used to detect "map_link unchanged" on PATCH.
    Returns dict subset to merge into payload."""
    out = {}
    has_lat = 'latitude' in data and data.get('latitude') not in ('', None)
    has_lng = 'longitude' in data and data.get('longitude') not in ('', None)
    if has_lat:
        try: out['latitude'] = float(data['latitude'])
        except (TypeError, ValueError): out['latitude'] = None
    if has_lng:
        try: out['longitude'] = float(data['longitude'])
        except (TypeError, ValueError): out['longitude'] = None

    if 'map_link' in data:
        link = (data.get('map_link') or '').strip() or None
        out['map_link'] = link
        if link and not (has_lat and has_lng):
            lat, lng = _coords_from_map_link(link)
            if lat is not None and lng is not None:
                out.setdefault('latitude', lat)
                out.setdefault('longitude', lng)
    return out


@app.route('/api/events', methods=['GET'])
def get_events():
    """List events from ha_events. Optional query: city=, type=, status=, upcoming=1."""
    if not supabase:
        return jsonify([]), 200
    try:
        query = supabase.table('ha_events').select('*').order('starts_at', desc=False)
        city = request.args.get('city', '').strip().lower()
        if city:
            query = query.eq('city', city)
        type_ = request.args.get('type', '').strip().lower()
        if type_ and type_ in EVENT_TYPES:
            query = query.eq('type', type_)
        status = request.args.get('status', '').strip().lower()
        if status and status in EVENT_STATUSES:
            query = query.eq('status', status)
        if request.args.get('upcoming') == '1':
            query = query.gte('starts_at', datetime.now(timezone.utc).isoformat())
        r = query.execute()
        return jsonify(r.data or []), 200
    except Exception as e:
        app.logger.error(f"Error fetching events: {e}")
        return jsonify([]), 200


@app.route('/api/events', methods=['POST'])
def create_event():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        title = (data.get('title') or '').strip()
        starts_at = (data.get('starts_at') or '').strip()
        type_ = (data.get('type') or '').strip().lower()
        if not title:
            return jsonify({'error': 'Title is required'}), 400
        if not starts_at:
            return jsonify({'error': 'starts_at is required'}), 400
        if type_ not in EVENT_TYPES:
            return jsonify({'error': f'type must be one of {sorted(EVENT_TYPES)}'}), 400
        status = (data.get('status') or 'idea').strip().lower()
        if status not in EVENT_STATUSES:
            status = 'idea'
        att_raw = (data.get('attendance') or '').strip().lower() or None
        if att_raw and att_raw not in EVENT_ATTENDANCE:
            return jsonify({'error': f'attendance must be one of {sorted(EVENT_ATTENDANCE)} or omitted'}), 400
        payload = {
            'city': (data.get('city') or 'london').strip().lower(),
            'type': type_,
            'title': title,
            'venue': (data.get('venue') or '').strip() or None,
            'starts_at': starts_at,
            'ends_at': (data.get('ends_at') or '').strip() or None,
            'link': (data.get('link') or '').strip() or None,
            'address': (data.get('address') or '').strip() or None,
            'notes': (data.get('notes') or '').strip() or None,
            'status': status,
            'tags': _normalise_tags(data.get('tags')),
        }
        if att_raw:
            payload['attendance'] = att_raw
        payload.update(_resolve_coords(data))
        r = supabase.table('ha_events').insert(payload).execute()
        return jsonify((r.data or [{}])[0]), 201
    except Exception as e:
        app.logger.error(f"Error creating event: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/events/<int:event_id>', methods=['PATCH'])
def update_event(event_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        payload = {}
        if 'city' in data: payload['city'] = (data.get('city') or '').strip().lower() or None
        if 'type' in data:
            t = (data.get('type') or '').strip().lower()
            if t and t not in EVENT_TYPES:
                return jsonify({'error': f'type must be one of {sorted(EVENT_TYPES)}'}), 400
            payload['type'] = t or None
        if 'title' in data: payload['title'] = (data.get('title') or '').strip() or None
        if 'venue' in data: payload['venue'] = (data.get('venue') or '').strip() or None
        if 'starts_at' in data: payload['starts_at'] = (data.get('starts_at') or '').strip() or None
        if 'ends_at' in data: payload['ends_at'] = (data.get('ends_at') or '').strip() or None
        if 'link' in data: payload['link'] = (data.get('link') or '').strip() or None
        if 'address' in data: payload['address'] = (data.get('address') or '').strip() or None
        if 'notes' in data: payload['notes'] = (data.get('notes') or '').strip() or None
        if 'status' in data:
            s = (data.get('status') or '').strip().lower()
            if s and s not in EVENT_STATUSES:
                return jsonify({'error': f'status must be one of {sorted(EVENT_STATUSES)}'}), 400
            payload['status'] = s or None
        if 'tags' in data: payload['tags'] = _normalise_tags(data.get('tags'))
        if 'attendance' in data:
            a = (data.get('attendance') or '').strip().lower()
            if a and a not in EVENT_ATTENDANCE:
                return jsonify({'error': f'attendance must be one of {sorted(EVENT_ATTENDANCE)}'}), 400
            payload['attendance'] = a or None
        payload.update(_resolve_coords(data))
        if not payload:
            return jsonify({'error': 'No fields to update'}), 400
        payload['updated_at'] = datetime.now(timezone.utc).isoformat()
        r = supabase.table('ha_events').update(payload).eq('id', event_id).execute()
        return jsonify((r.data or [{}])[0]), 200
    except Exception as e:
        app.logger.error(f"Error updating event {event_id}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/events/<int:event_id>', methods=['DELETE'])
def delete_event(event_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_events').delete().eq('id', event_id).execute()
        return jsonify({'ok': True}), 200
    except Exception as e:
        app.logger.error(f"Error deleting event {event_id}: {e}")
        return jsonify({'error': str(e)}), 500


# ---------- Import helpers (DICE, Songkick, …) ----------


@app.route('/api/import/dice', methods=['POST'])
@app.route('/api/import/event-url', methods=['POST'])
def import_event_listing_url():
    """POST JSON { url } — supports dice.fm and songkick.com concert pages; returns { event, place }."""
    try:
        from dice_import import fetch_dice_event, place_payload_from_dice_event
    except ImportError as e:
        app.logger.error('dice_import unavailable: %s', e)
        return jsonify({'error': 'Import helper not available'}), 503
    data = request.get_json() or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url is required'}), 400
    host = (urlparse(url).netloc or '').lower()
    try:
        if 'songkick.com' in host:
            try:
                from songkick_import import fetch_songkick_event
            except ImportError as e:
                app.logger.error('songkick_import unavailable: %s', e)
                return jsonify({'error': 'Songkick import not available'}), 503
            ev = fetch_songkick_event(url)
        elif 'dice.fm' in host:
            ev = fetch_dice_event(url)
        else:
            return jsonify({'error': 'Unsupported URL. Use a dice.fm or songkick.com concert link.'}), 400
        place = place_payload_from_dice_event(ev)
        return jsonify({'event': ev, 'place': place}), 200
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        app.logger.exception('import_event_listing_url failed')
        return jsonify({'error': str(e)}), 500


# ---------- Things to do (ha_things_to_do) ----------

@app.route('/api/things-to-do', methods=['GET'])
def get_things_to_do():
    """List places from ha_things_to_do. Optional query: city=, category=, attended=1, booked=1."""
    if not supabase:
        return jsonify([]), 200
    try:
        query = supabase.table('ha_things_to_do').select('*').order('created_at', desc=True)
        city = request.args.get('city', '').strip().lower()
        if city:
            query = query.eq('city', city)
        category = request.args.get('category', '').strip()
        if category:
            query = query.eq('category', category)
        if request.args.get('attended') == '1':
            query = query.eq('attended', True)
        if request.args.get('booked') == '1':
            query = query.eq('booked', True)
        r = query.execute()
        return jsonify(r.data or []), 200
    except Exception as e:
        app.logger.error(f"Error fetching things-to-do: {e}")
        return jsonify([]), 200


@app.route('/api/things-to-do', methods=['POST'])
def create_thing_to_do():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'Name is required'}), 400
        last_visited = (data.get('last_visited') or '').strip() or None
        payload = {
            'city': (data.get('city') or 'london').strip().lower(),
            'name': name,
            'category': (data.get('category') or '').strip() or None,
            'link': (data.get('link') or '').strip() or None,
            'address': (data.get('address') or '').strip() or None,
            'notes': (data.get('notes') or '').strip() or None,
            'booked': bool(data.get('booked', False)),
            'attended': bool(data.get('attended', False)),
            'last_visited': last_visited,
            'tags': _normalise_tags(data.get('tags')),
        }
        payload.update(_resolve_coords(data))
        r = supabase.table('ha_things_to_do').insert(payload).execute()
        return jsonify((r.data or [{}])[0]), 201
    except Exception as e:
        app.logger.error(f"Error creating thing-to-do: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/things-to-do/<int:thing_id>', methods=['PATCH'])
def update_thing_to_do(thing_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        payload = {}
        if 'city' in data: payload['city'] = (data.get('city') or '').strip().lower() or None
        if 'name' in data: payload['name'] = (data.get('name') or '').strip() or None
        if 'category' in data: payload['category'] = (data.get('category') or '').strip() or None
        if 'link' in data: payload['link'] = (data.get('link') or '').strip() or None
        if 'address' in data: payload['address'] = (data.get('address') or '').strip() or None
        if 'notes' in data: payload['notes'] = (data.get('notes') or '').strip() or None
        if 'booked' in data: payload['booked'] = bool(data.get('booked'))
        if 'attended' in data: payload['attended'] = bool(data.get('attended'))
        if 'last_visited' in data:
            lv = (data.get('last_visited') or '').strip()
            payload['last_visited'] = lv or None
        if 'tags' in data: payload['tags'] = _normalise_tags(data.get('tags'))
        payload.update(_resolve_coords(data))
        if not payload:
            return jsonify({'error': 'No fields to update'}), 400
        payload['updated_at'] = datetime.now(timezone.utc).isoformat()
        r = supabase.table('ha_things_to_do').update(payload).eq('id', thing_id).execute()
        return jsonify((r.data or [{}])[0]), 200
    except Exception as e:
        app.logger.error(f"Error updating thing-to-do {thing_id}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/things-to-do/<int:thing_id>', methods=['DELETE'])
def delete_thing_to_do(thing_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_things_to_do').delete().eq('id', thing_id).execute()
        return jsonify({'ok': True}), 200
    except Exception as e:
        app.logger.error(f"Error deleting thing-to-do {thing_id}: {e}")
        return jsonify({'error': str(e)}), 500


# ---------- Restaurants (ha_restaurants) ----------

DAYS_OF_WEEK = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']


@app.route('/restaurants/')
def restaurants():
    return render_template('restaurants.html')


def _resolve_google_maps_url(url):
    """Resolve a Google Maps URL to a canonical google.com/maps/place link."""
    if not url:
        return url
    url = url.strip()
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        'Accept-Language': 'en-GB,en;q=0.9',
    }
    host = urlparse(url).netloc.lower()
    is_short = 'goo.gl' in host or 'maps.app' in host
    final_url = url
    try:
        resp = requests.get(url, allow_redirects=True, timeout=12, headers=headers)
        final_url = resp.url
        if is_short and 'google.com/maps' not in final_url.lower():
            html = resp.text
            if 'google.com/maps/place' not in html.lower():
                resp = requests.get(url, allow_redirects=True, timeout=12, headers={'User-Agent': 'Mozilla/5.0'})
                html = resp.text
            m = re.search(r'https://(?:www\.)?google\.com/maps/place/[^"\s<>\\]+', html, re.I)
            if m:
                final_url = unescape(m.group(0))
    except Exception:
        pass
    return final_url


def _place_name_from_maps_url(url):
    path = urlparse(url).path
    m = re.match(r'/maps/place/([^/@]+)', path)
    if not m:
        return None
    name = unquote(m.group(1)).replace('+', ' ').strip()
    name = unescape(name)
    name = re.sub(r'[,\s]+$', '', name)
    return name or None


def _parse_google_maps_url(url):
    """Best-effort extraction of name + coords from a Google Maps URL.
    Follows short-URL redirects (maps.app.goo.gl, goo.gl/maps) and scrapes
    embedded canonical links when no HTTP redirect is returned.
    Returns dict with any fields that could be extracted."""
    out = {}
    if not url:
        return out
    url = url.strip()
    final_url = _resolve_google_maps_url(url)

    name = _place_name_from_maps_url(final_url)
    if name:
        out['name'] = name

    lat, lng = _coords_from_map_link(final_url)
    if lat is not None:
        out['latitude'] = lat
        out['longitude'] = lng

    out['google_maps_link'] = final_url
    return out


def _guess_stay_type_from_maps(name, url):
    blob = ((name or '') + ' ' + (url or '')).lower()
    if 'airbnb' in blob:
        return 'airbnb'
    if 'hostel' in blob:
        return 'hostel'
    if 'b&b' in blob or 'b and b' in blob or 'bed and breakfast' in blob:
        return 'b_and_b'
    if any(w in blob for w in ('hotel', ' inn', ' lodge', ' resort', ' guesthouse', ' guest house')):
        return 'hotel'
    return 'other'


def _google_maps_page_html(maps_url):
    """Fetch Google Maps place page HTML (with consent cookies)."""
    if not maps_url or 'google.com/maps' not in maps_url.lower():
        return None
    headers = {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        'Accept-Language': 'en-GB,en;q=0.9',
        'Cookie': 'CONSENT=YES+1; SOCS=CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_L2mBg',
    }
    try:
        resp = requests.get(maps_url, headers=headers, timeout=12)
        resp.raise_for_status()
        return resp.text
    except Exception as e:
        app.logger.warning(f'Google Maps page fetch failed: {e}')
        return None


def _google_maps_api_key():
    """Return a Google Maps/Places API key from environment (user-provided)."""
    return (os.getenv('GOOGLE_MAPS_API_KEY') or os.getenv('GOOGLE_PLACES_API_KEY') or '').strip() or None


def _normalize_place_name_for_search(name):
    if not name:
        return name
    n = name.strip()
    for suffix in (
        ' Hotel and Restaurant', ' Hotel & Restaurant', ' Hotel and Spa',
        ' Hotel', ' Restaurant', ' Inn', ' Resort', ' Lodge',
    ):
        if n.lower().endswith(suffix.lower()):
            n = n[: -len(suffix)].strip()
            break
    return n


def _wikipedia_place_photo(name, location_hint=None):
    """Find a thumbnail for well-known places via Wikipedia search."""
    if not name:
        return None
    search_names = []
    short = _normalize_place_name_for_search(name)
    if short:
        search_names.append(short)
    if name not in search_names:
        search_names.append(name)

    best = None
    best_score = -1
    for search_name in search_names:
        query = search_name
        try:
            resp = requests.get(
                'https://en.wikipedia.org/w/api.php',
                params={
                    'action': 'query',
                    'generator': 'search',
                    'gsrsearch': query,
                    'gsrlimit': 5,
                    'prop': 'pageimages',
                    'piprop': 'thumbnail',
                    'pithumbsize': 800,
                    'format': 'json',
                },
                headers={'User-Agent': 'HighgateAvenue/1.0 (travel stays)'},
                timeout=10,
            )
            resp.raise_for_status()
            pages = (resp.json().get('query') or {}).get('pages') or {}
        except Exception as e:
            app.logger.warning(f'Wikipedia thumbnail lookup failed: {e}')
            continue

        ordered = sorted(pages.values(), key=lambda p: p.get('index', 999))
        for page in ordered:
            thumb = (page.get('thumbnail') or {}).get('source')
            if not thumb:
                continue
            title = (page.get('title') or '').strip()
            title_lower = title.lower()
            short_lower = (short or '').lower()
            if short_lower and title_lower == short_lower:
                return thumb
            score = 0
            for candidate in (short, name):
                if not candidate:
                    continue
                cand_lower = candidate.lower()
                if title_lower == cand_lower:
                    score += 100
                elif cand_lower in title_lower or title_lower in cand_lower:
                    score += 25
                for word in cand_lower.split():
                    if len(word) > 3 and word in title_lower:
                        score += 4
            if location_hint and location_hint.lower() == title_lower:
                score -= 10
            if score > best_score:
                best_score = score
                best = thumb
        if best_score >= 25:
            break

    if location_hint and (not best or best_score < 50):
        return _wikipedia_place_photo(short or name, None) or best
    return best


def _google_maps_place_photo_api(name, lat, lng):
    """Fetch the default place photo via Google Places API (Find Place + Place Photo)."""
    api_key = _google_maps_api_key()
    if not api_key or not name:
        return None
    params = {
        'input': name,
        'inputtype': 'textquery',
        'fields': 'photos',
        'key': api_key,
    }
    if lat is not None and lng is not None:
        params['locationbias'] = f'circle:500@{lat},{lng}'
    try:
        resp = requests.get(
            'https://maps.googleapis.com/maps/api/place/findplacefromtext/json',
            params=params,
            timeout=12,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get('status') not in ('OK', 'ZERO_RESULTS'):
            app.logger.warning(f'Places findplace status: {data.get("status")} {data.get("error_message")}')
            return None
        candidates = data.get('candidates') or []
        if not candidates:
            return None
        photos = candidates[0].get('photos') or []
        if not photos:
            return None
        photo_ref = photos[0].get('photo_reference')
        if not photo_ref:
            return None
        return (
            'https://maps.googleapis.com/maps/api/place/photo'
            f'?maxwidth=800&photo_reference={quote(photo_ref)}&key={api_key}'
        )
    except Exception as e:
        app.logger.warning(f'Google Places photo lookup failed: {e}')
    return None


def _google_maps_place_photo(name, lat, lng, location_hint=None):
    """Best-effort hotel/place photo — Places API, then Wikipedia."""
    return (
        _google_maps_place_photo_api(name, lat, lng)
        or _wikipedia_place_photo(name, location_hint)
    )


def _google_maps_og_image(maps_url):
    """Map preview thumbnail — not used for stay cards."""
    html = _google_maps_page_html(maps_url)
    if not html:
        return None
    m = re.search(r'property="og:image"\s+content="([^"]+)"', html, re.I)
    if not m:
        m = re.search(r'content="([^"]+)"\s+property="og:image"', html, re.I)
    if m:
        url = unescape(m.group(1).replace('&amp;', '&'))
        if 'staticmap' in url:
            return url
    return None


def _reverse_geocode_label(lat, lng):
    """Return {location_name, address} from coordinates via Nominatim."""
    if lat is None or lng is None:
        return {}
    try:
        resp = requests.get(
            'https://nominatim.openstreetmap.org/reverse',
            params={'lat': lat, 'lon': lng, 'format': 'json'},
            headers={'User-Agent': 'HighgateAvenue/1.0 (travel stays)'},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        app.logger.warning(f'Reverse geocode failed: {e}')
        return {}
    address = data.get('address') or {}
    location_name = (
        address.get('village')
        or address.get('town')
        or address.get('city')
        or address.get('municipality')
        or address.get('county')
    )
    out = {}
    if location_name:
        out['location_name'] = location_name
    display = (data.get('display_name') or '').strip()
    if display:
        out['address'] = display
    return out


def _parse_stay_from_maps_url(url):
    parsed = _parse_google_maps_url(url)
    if not parsed:
        return {}
    name = parsed.get('name')
    link = parsed.get('google_maps_link') or url.strip()
    out = {'link': link}
    if name:
        out['title'] = name
    out['stay_type'] = _guess_stay_type_from_maps(name, link)

    lat = parsed.get('latitude')
    lng = parsed.get('longitude')
    geo = _reverse_geocode_label(lat, lng)
    if geo.get('location_name'):
        out['location_name'] = geo['location_name']
    if geo.get('address'):
        out['notes'] = geo['address']

    image_url = _google_maps_place_photo(name, lat, lng, geo.get('location_name'))
    if image_url:
        out['image_url'] = image_url

    return out


def _airbnb_listing_id_from_url(url):
    if not url:
        return None
    m = re.search(r'airbnb\.[^/]+/rooms/(\d+)', url, re.I)
    return m.group(1) if m else None


def _clean_airbnb_url(url):
    parsed = urlparse(url.strip())
    listing_id = _airbnb_listing_id_from_url(url)
    if not listing_id:
        return url.split('#')[0].split('?')[0]
    path = f'/rooms/{listing_id}'
    query_params = parse_qs(parsed.query)
    keep = {}
    for key in ('check_in', 'check_out'):
        values = query_params.get(key) or []
        if values and values[0]:
            keep[key] = values[0]
    query = urlencode(keep) if keep else ''
    return urlunparse((parsed.scheme or 'https', parsed.netloc or 'www.airbnb.co.uk', path, '', query, ''))


def _meta_content(html, prop):
    if not html:
        return None
    m = re.search(rf'property="{re.escape(prop)}"\s+content="([^"]+)"', html, re.I)
    if not m:
        m = re.search(rf'content="([^"]+)"\s+property="{re.escape(prop)}"', html, re.I)
    return unescape(m.group(1).replace('&amp;', '&')) if m else None


def _parse_stay_from_airbnb_url(url):
    """Fetch Airbnb listing fields from HTML / JSON-LD."""
    listing_id = _airbnb_listing_id_from_url(url)
    if not listing_id:
        return {}
    clean_url = _clean_airbnb_url(url)
    query_params = parse_qs(urlparse(url).query)
    check_in = (query_params.get('check_in') or [None])[0]
    check_out = (query_params.get('check_out') or [None])[0]
    location_param = (query_params.get('location') or [None])[0]

    try:
        resp = requests.get(url.split('#')[0], headers=_CAR_LISTING_HEADERS, timeout=18)
        resp.raise_for_status()
        html = resp.text
    except Exception as e:
        app.logger.warning(f'Airbnb fetch failed for {listing_id}: {e}')
        out = {'link': clean_url, 'stay_type': 'airbnb'}
        if check_in:
            out['check_in_date'] = check_in
        if check_out:
            out['check_out_date'] = check_out
        if location_param:
            out['location_name'] = unquote(location_param).replace('+', ' ').strip()
        return out

    rental_ld = None
    product_ld = None
    for m in re.finditer(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.I | re.S):
        try:
            data = json.loads(m.group(1))
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        ld_type = data.get('@type')
        if ld_type == 'VacationRental':
            rental_ld = data
        elif ld_type == 'Product' and not product_ld:
            product_ld = data

    ld = rental_ld or product_ld or {}
    title = (ld.get('name') or _meta_content(html, 'og:description') or '').strip() or None
    description = (ld.get('description') or '').strip() or None

    location_name = None
    address = ld.get('address') or {}
    if isinstance(address, dict):
        location_name = (address.get('addressLocality') or address.get('addressRegion') or '').strip() or None
    if not location_name:
        og_title = _meta_content(html, 'og:title') or ''
        loc_match = re.search(r'\bin\s+([^·]+)', og_title)
        if loc_match:
            location_name = loc_match.group(1).strip()
    if not location_name and location_param:
        location_name = unquote(location_param).replace('+', ' ').strip()

    image_url = _meta_content(html, 'og:image')
    images = ld.get('image') or []
    if isinstance(images, list):
        for img in images:
            if not isinstance(img, str):
                continue
            if img.lower().endswith('.jpeg') or img.lower().endswith('.jpg'):
                image_url = img
                break
        if not image_url and images:
            image_url = images[0] if isinstance(images[0], str) else None

    rating_line = None
    rating = ld.get('aggregateRating') or {}
    if isinstance(rating, dict) and rating.get('ratingValue'):
        count = rating.get('ratingCount') or rating.get('reviewCount')
        rating_line = f"★{rating['ratingValue']}"
        if count:
            rating_line += f" · {count} reviews"

    out = {
        'link': clean_url,
        'stay_type': 'airbnb',
    }
    if title:
        out['title'] = title
    if location_name:
        out['location_name'] = location_name
    if image_url:
        out['image_url'] = image_url
    if check_in:
        out['check_in_date'] = check_in
    if check_out:
        out['check_out_date'] = check_out
    if description:
        out['notes'] = description[:1000]
    if rating_line:
        out['pros'] = rating_line

    return out


def _booking_hotel_slug_from_url(url):
    if not url:
        return None
    m = re.search(r'booking\.com/hotel/[^/]+/([^./?#]+)', url, re.I)
    return m.group(1) if m else None


def _booking_country_from_url(url):
    if not url:
        return None
    m = re.search(r'booking\.com/hotel/([^/]+)/', url, re.I)
    return m.group(1) if m else None


def _clean_booking_url(url):
    parsed = urlparse(url.strip())
    path_match = re.search(r'(/hotel/.+\.html)', parsed.path, re.I)
    path = path_match.group(1) if path_match else parsed.path
    query_params = parse_qs(parsed.query)
    keep = {}
    for key in ('checkin', 'checkout', 'group_adults', 'no_rooms'):
        values = query_params.get(key) or []
        if values and values[0]:
            keep[key] = values[0]
    query = urlencode(keep) if keep else ''
    return urlunparse((parsed.scheme or 'https', parsed.netloc or 'www.booking.com', path, '', query, ''))


def _humanize_booking_slug(slug):
    if not slug:
        return None
    base = slug.split('.')[0]
    if '-' in base:
        return ' '.join(part.capitalize() for part in base.replace('_', '-').split('-'))
    if base.lower().startswith('hotel') and len(base) > 5:
        return f'Hotel {base[5:].title()}'
    return base.replace('_', ' ').title()


def _booking_fetch_blocked(resp):
    if resp.status_code in (202, 403, 429):
        return True
    html = resp.text or ''
    if len(html) < 15000:
        return True
    if 'reportChallengeError' in html or 'window.aws' in html:
        return True
    return False


def _parse_booking_html(html):
    """Parse Booking.com hotel page HTML (JSON-LD / Open Graph)."""
    if not html:
        return {}
    out = {}
    hotel_ld = None
    for m in re.finditer(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.I | re.S):
        try:
            data = json.loads(m.group(1))
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            ld_type = item.get('@type')
            if ld_type in ('Hotel', 'LodgingBusiness'):
                hotel_ld = item
                break
        if hotel_ld:
            break

    title = (hotel_ld or {}).get('name') or _meta_content(html, 'og:title')
    if title:
        title = re.sub(r'\s*[-|·].*$', '', title).strip()
        title = re.sub(r'\s*\([^)]*\)\s*$', '', title).strip()
        out['title'] = title or None

    address = (hotel_ld or {}).get('address') or {}
    if isinstance(address, dict):
        location_name = (address.get('addressLocality') or address.get('addressRegion') or '').strip() or None
        if location_name:
            out['location_name'] = location_name

    if not out.get('location_name'):
        og_title = _meta_content(html, 'og:title') or out.get('title') or ''
        loc_match = re.search(r',\s*([^,(|]+?)(?:\s*\(|$)', og_title)
        if loc_match:
            out['location_name'] = loc_match.group(1).strip()

    image_url = _meta_content(html, 'og:image')
    images = (hotel_ld or {}).get('image') or []
    if isinstance(images, list):
        for img in images:
            if isinstance(img, str) and 'bstatic.com' in img:
                image_url = img
                break
        if not image_url and images and isinstance(images[0], str):
            image_url = images[0]
    if image_url:
        out['image_url'] = image_url

    description = ((hotel_ld or {}).get('description') or _meta_content(html, 'og:description') or '').strip()
    if description:
        out['notes'] = description[:1000]

    rating = (hotel_ld or {}).get('aggregateRating') or {}
    if isinstance(rating, dict) and rating.get('ratingValue'):
        count = rating.get('ratingCount') or rating.get('reviewCount')
        rating_line = f"★{rating['ratingValue']}/10"
        if count:
            rating_line += f" · {count} reviews"
        out['pros'] = rating_line

    return out


def _parse_booking_jina_markdown(text):
    """Parse hotel fields from r.jina.ai markdown fallback."""
    if not text:
        return {}
    out = {}
    title_match = re.search(r'^Title:\s*(.+)$', text, re.M)
    if title_match:
        raw = title_match.group(1).strip()
        raw = re.sub(r'\s*\([^)]*\)\s*$', '', raw).strip()
        if ',' in raw:
            title, location_name = [part.strip() for part in raw.split(',', 1)]
            out['title'] = title
            out['location_name'] = location_name
        else:
            out['title'] = raw

    for img in re.findall(r'!\[[^\]]*\]\((https://[^)]+)\)', text):
        if 'bstatic.com/xdata/images/hotel' in img:
            out['image_url'] = img
            break

    rating_match = re.search(
        r'Scored\s+([\d.]+).*?(\d[\d,]*)\s+reviews',
        text,
        re.I | re.S,
    )
    if rating_match:
        review_count = rating_match.group(2).replace(',', '')
        out['pros'] = f"★{rating_match.group(1)}/10 · {review_count} reviews"

    located_match = re.search(r'(Located in [^\n#]{20,500})', text)
    if located_match:
        out['notes'] = located_match.group(1).strip()[:1000]

    return out


def _fetch_booking_via_jina(url):
    try:
        resp = requests.get(
            f'https://r.jina.ai/{url.split("#")[0]}',
            headers={'Accept': 'text/plain', 'User-Agent': 'HighgateAvenue/1.0 (travel stays)'},
            timeout=45,
        )
        resp.raise_for_status()
        if len(resp.text) < 500 or 'Title:' not in resp.text:
            return {}
        return _parse_booking_jina_markdown(resp.text)
    except Exception as e:
        app.logger.warning(f'Booking.com Jina fallback failed: {e}')
        return {}


def _parse_stay_from_booking_url(url):
    """Fetch Booking.com listing fields from HTML or a reader fallback."""
    slug = _booking_hotel_slug_from_url(url)
    if not slug:
        return {}
    clean_url = _clean_booking_url(url)
    query_params = parse_qs(urlparse(url).query)
    check_in = (query_params.get('checkin') or [None])[0]
    check_out = (query_params.get('checkout') or [None])[0]

    parsed = {}
    try:
        resp = requests.get(url.split('#')[0], headers=_CAR_LISTING_HEADERS, timeout=18)
        if resp.status_code == 200 and not _booking_fetch_blocked(resp):
            parsed = _parse_booking_html(resp.text)
    except Exception as e:
        app.logger.warning(f'Booking.com fetch failed for {slug}: {e}')

    if not parsed.get('title'):
        parsed = {**parsed, **_fetch_booking_via_jina(url)}

    out = {
        'link': clean_url,
        'stay_type': 'hotel',
    }
    if check_in:
        out['check_in_date'] = check_in
    if check_out:
        out['check_out_date'] = check_out

    for key in ('title', 'location_name', 'image_url', 'notes', 'pros'):
        value = parsed.get(key)
        if value:
            out[key] = value

    if not out.get('title'):
        out['title'] = _humanize_booking_slug(slug)

    return out


def _parse_stay_preview(url):
    """Fetch stay listing fields from a supported listing URL."""
    url_lower = url.lower()
    if 'airbnb.' in url_lower:
        return _parse_stay_from_airbnb_url(url)
    if 'booking.com' in url_lower:
        return _parse_stay_from_booking_url(url)
    if any(token in url_lower for token in ('google', 'goo.gl', 'maps.app')):
        return _parse_stay_from_maps_url(url)
    return None


@app.route('/api/trip-stays/preview')
def trip_stay_preview():
    """GET ?url= — parse a Google Maps, Airbnb, or Booking.com link for stay autofill."""
    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url is required'}), 400
    if not url.startswith(('http://', 'https://')):
        return jsonify({'error': 'Invalid URL'}), 400
    url_lower = url.lower()
    supported = ('google', 'goo.gl', 'maps.app', 'airbnb.', 'booking.com')
    if not any(token in url_lower for token in supported):
        return jsonify({'error': 'Supported links: Google Maps, Airbnb, or Booking.com URLs'}), 400
    data = _parse_stay_preview(url)
    if not data or not (data.get('title') or data.get('link')):
        return jsonify({'error': 'Could not extract details from this URL'}), 400
    return jsonify(data), 200


@app.route('/api/restaurants/preview')
def restaurant_preview():
    """GET ?url= — parse a Google Maps link and return what we can."""
    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'url is required'}), 400
    if not url.startswith(('http://', 'https://')):
        return jsonify({'error': 'Invalid URL'}), 400
    data = _parse_google_maps_url(url)
    if not data:
        return jsonify({'error': 'Could not extract details from this URL'}), 400
    return jsonify(data), 200


@app.route('/api/restaurants', methods=['GET'], strict_slashes=False)
def get_restaurants():
    """List all restaurants. ?day=monday returns only those with a deal on that day."""
    if not supabase:
        return jsonify([]), 200
    try:
        query = supabase.table('ha_restaurants').select('*').order('name')
        day = (request.args.get('day') or '').strip().lower()
        if day and day in DAYS_OF_WEEK:
            query = query.cs('deal_days', [day])
        r = query.execute()
        return jsonify(r.data or []), 200
    except Exception as e:
        app.logger.error(f'Error fetching restaurants: {e}')
        return jsonify([]), 200


@app.route('/api/restaurants', methods=['POST'], strict_slashes=False)
def create_restaurant():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'name is required'}), 400
        deal_days_raw = data.get('deal_days') or []
        deal_days = [d for d in deal_days_raw if d in DAYS_OF_WEEK]
        payload = {
            'name': name,
            'address': (data.get('address') or '').strip() or None,
            'cuisine': (data.get('cuisine') or '').strip() or None,
            'google_maps_link': (data.get('google_maps_link') or '').strip() or None,
            'phone': (data.get('phone') or '').strip() or None,
            'website': (data.get('website') or '').strip() or None,
            'notes': (data.get('notes') or '').strip() or None,
            'deal': (data.get('deal') or '').strip() or None,
            'deal_days': deal_days or None,
        }
        coords = _resolve_coords({
            'map_link': payload['google_maps_link'],
            'latitude': data.get('latitude'),
            'longitude': data.get('longitude'),
        })
        if coords.get('latitude') is not None:
            payload['latitude'] = coords['latitude']
        if coords.get('longitude') is not None:
            payload['longitude'] = coords['longitude']
        r = supabase.table('ha_restaurants').insert(payload).execute()
        return jsonify((r.data or [payload])[0]), 201
    except Exception as e:
        app.logger.error(f'Error creating restaurant: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/restaurants/<int:restaurant_id>', methods=['PATCH'])
def update_restaurant(restaurant_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        payload = {}
        str_fields = ('name', 'address', 'cuisine', 'google_maps_link', 'phone', 'website', 'notes', 'deal')
        for f in str_fields:
            if f in data:
                payload[f] = (data[f] or '').strip() or None
        if 'deal_days' in data:
            days = data['deal_days'] or []
            payload['deal_days'] = [d for d in days if d in DAYS_OF_WEEK] or None
        if 'latitude' in data or 'longitude' in data or 'google_maps_link' in data:
            coords = _resolve_coords({
                'map_link': data.get('google_maps_link'),
                'latitude': data.get('latitude'),
                'longitude': data.get('longitude'),
            })
            if coords.get('latitude') is not None:
                payload['latitude'] = coords['latitude']
            if coords.get('longitude') is not None:
                payload['longitude'] = coords['longitude']
        if not payload:
            return jsonify({'error': 'No fields to update'}), 400
        payload['updated_at'] = datetime.now(timezone.utc).isoformat()
        r = supabase.table('ha_restaurants').update(payload).eq('id', restaurant_id).execute()
        return jsonify((r.data or [payload])[0]), 200
    except Exception as e:
        app.logger.error(f'Error updating restaurant {restaurant_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/restaurants/<int:restaurant_id>', methods=['DELETE'])
def delete_restaurant(restaurant_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_restaurants').delete().eq('id', restaurant_id).execute()
        return jsonify({'ok': True}), 200
    except Exception as e:
        app.logger.error(f'Error deleting restaurant {restaurant_id}: {e}')
        return jsonify({'error': str(e)}), 500


# ---------- Travel (ha_trips / ha_trip_locations / ha_trip_stays) ----------

TRIP_STATUSES = {'planning', 'booked', 'completed'}
STAY_TYPES = {'hotel', 'airbnb', 'b_and_b', 'hostel', 'other'}
STAY_STATUSES = {'considering', 'shortlist', 'rejected', 'booked'}
PACKING_BAGS = {'hand_luggage', 'suitcase'}
PACKING_PEOPLE = {'shared', 'conor', 'cian', 'rebecca'}


def _normalize_packing_person(value):
    person = (value or 'shared').strip().lower()
    return person if person in PACKING_PEOPLE else 'shared'


def _is_packing_table_missing(exc):
    text = str(exc)
    return 'PGRST205' in text or (
        'ha_trip_packing_items' in text and 'Could not find the table' in text
    )


# Default family holiday packing list (added per trip via template endpoint).
TRIP_PACKING_TEMPLATE = [
    {'name': 'Milton', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Bottles', 'bag': 'hand_luggage', 'person': 'cian'},
    {'name': 'Bottles', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Bubble Bath', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'Lotions [Day/ Night]', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Nappies', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Formula', 'bag': 'hand_luggage', 'person': 'cian'},
    {'name': 'Formula', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'SMA Milk', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Socks', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Night Suits', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Sleep Sack', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Tops', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Body Suits', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Bibs', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Muslims', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Calpol', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'teething gel', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Toys', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Hat', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Boks Pills', 'bag': 'hand_luggage', 'person': 'rebecca'},
    {'name': 'Contacts', 'bag': 'hand_luggage', 'person': 'rebecca'},
    {'name': 'sunglasses', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'Nail File', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'Wipes', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Trousers', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'Swimming Stuff', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'Passports', 'bag': 'hand_luggage', 'person': 'conor'},
    {'name': 'Visas', 'bag': 'hand_luggage', 'person': 'conor'},
    {'name': 'Travel sims', 'bag': 'hand_luggage', 'person': 'conor'},
    {'name': 'Ipad', 'bag': 'hand_luggage', 'person': 'conor'},
    {'name': 'Laptop + Charger', 'bag': 'hand_luggage', 'person': 'conor'},
    {'name': 'Battery Pack', 'bag': 'hand_luggage', 'person': 'conor'},
    {'name': 'Switch', 'bag': 'hand_luggage', 'person': 'conor'},
    {'name': 'Rockit', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Chargers', 'bag': 'hand_luggage', 'person': 'conor'},
    {'name': 'Deodrant', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'Toothpaste', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'Turle sleep', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Travel Cot', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'cradle cap shampoo', 'bag': 'suitcase', 'person': 'cian'},
    {'name': 'Towel', 'bag': 'suitcase', 'person': 'shared'},
    {'name': 'Eyemask', 'bag': 'suitcase', 'person': 'shared'},
]

TRIP_PACKING_TEMPLATE_LEN = len(TRIP_PACKING_TEMPLATE)

# Old template spellings → canonical holiday list name (rename on sync).
PACKING_TEMPLATE_NAME_ALIASES = {
    'muslins': 'Muslims',
    'ipad': 'Ipad',
}


def _trip_row_dates(row):
    if not row:
        return row
    for key in ('start_date', 'end_date'):
        if row.get(key) and hasattr(row[key], 'isoformat'):
            row[key] = row[key].isoformat()[:10]
    return row


def _fetch_trip_bundle(trip_id):
    """Return trip dict with locations[] and stays[] nested."""
    tr = supabase.table('ha_trips').select('*').eq('id', trip_id).execute()
    rows = tr.data or []
    if not rows:
        return None
    trip = _trip_row_dates(rows[0])
    loc_r = supabase.table('ha_trip_locations').select('*').eq('trip_id', trip_id).order('sort_order').order('start_date').execute()
    stay_r = supabase.table('ha_trip_stays').select('*').eq('trip_id', trip_id).order('sort_order').order('created_at').execute()
    locations = [_trip_row_dates(dict(x)) for x in (loc_r.data or [])]
    stays = [dict(x) for x in (stay_r.data or [])]
    for loc in locations:
        loc['stays'] = [s for s in stays if s.get('location_id') == loc['id']]
    trip['locations'] = locations
    trip['trip_stays'] = [s for s in stays if not s.get('location_id')]
    try:
        pack_r = supabase.table('ha_trip_packing_items').select('*').eq('trip_id', trip_id).order('sort_order').order('id').execute()
        trip['packing_items'] = [dict(x) for x in (pack_r.data or [])]
    except Exception as e:
        app.logger.warning(f'Packing items unavailable for trip {trip_id}: {e}')
        trip['packing_items'] = []
        if _is_packing_table_missing(e):
            trip['packing_db_missing'] = True
    return trip


@app.route('/api/trips', methods=['GET'], strict_slashes=False)
def get_trips():
    if not supabase:
        return jsonify([]), 200
    try:
        trip_id = request.args.get('id')
        if trip_id:
            bundle = _fetch_trip_bundle(int(trip_id))
            if not bundle:
                return jsonify({'error': 'Trip not found'}), 404
            return jsonify(bundle), 200
        r = supabase.table('ha_trips').select('*').order('start_date').order('created_at').execute()
        trips = [_trip_row_dates(dict(t)) for t in (r.data or [])]
        return jsonify(trips), 200
    except Exception as e:
        app.logger.error(f'Error fetching trips: {e}')
        return jsonify([]), 200


@app.route('/api/trips', methods=['POST'], strict_slashes=False)
def create_trip():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        title = (data.get('title') or '').strip()
        if not title:
            return jsonify({'error': 'title is required'}), 400
        status = (data.get('status') or 'planning').strip().lower()
        if status not in TRIP_STATUSES:
            status = 'planning'
        payload = {
            'title': title,
            'start_date': data.get('start_date') or None,
            'end_date': data.get('end_date') or None,
            'notes': (data.get('notes') or '').strip() or None,
            'status': status,
        }
        r = supabase.table('ha_trips').insert(payload).execute()
        rows = r.data or []
        return jsonify(_trip_row_dates(rows[0] if rows else payload)), 201
    except Exception as e:
        app.logger.error(f'Error creating trip: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trips/<int:trip_id>', methods=['PATCH'])
def update_trip(trip_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        payload = {}
        if 'title' in data:
            payload['title'] = (data.get('title') or '').strip()
        if 'start_date' in data:
            payload['start_date'] = data.get('start_date') or None
        if 'end_date' in data:
            payload['end_date'] = data.get('end_date') or None
        if 'notes' in data:
            payload['notes'] = (data.get('notes') or '').strip() or None
        if 'status' in data:
            st = (data.get('status') or 'planning').strip().lower()
            payload['status'] = st if st in TRIP_STATUSES else 'planning'
        if not payload:
            return jsonify({'error': 'No fields to update'}), 400
        payload['updated_at'] = datetime.now(timezone.utc).isoformat()
        r = supabase.table('ha_trips').update(payload).eq('id', trip_id).execute()
        rows = r.data or []
        return jsonify(_trip_row_dates(rows[0] if rows else payload)), 200
    except Exception as e:
        app.logger.error(f'Error updating trip {trip_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trips/<int:trip_id>', methods=['DELETE'])
def delete_trip(trip_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_trips').delete().eq('id', trip_id).execute()
        return jsonify({'ok': True}), 200
    except Exception as e:
        app.logger.error(f'Error deleting trip {trip_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-locations', methods=['POST'], strict_slashes=False)
def create_trip_location():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        trip_id = data.get('trip_id')
        name = (data.get('name') or '').strip()
        if not trip_id or not name:
            return jsonify({'error': 'trip_id and name are required'}), 400
        payload = {
            'trip_id': int(trip_id),
            'name': name,
            'start_date': data.get('start_date') or None,
            'end_date': data.get('end_date') or None,
            'notes': (data.get('notes') or '').strip() or None,
            'sort_order': int(data.get('sort_order') or 0),
        }
        r = supabase.table('ha_trip_locations').insert(payload).execute()
        rows = r.data or []
        return jsonify(_trip_row_dates(rows[0] if rows else payload)), 201
    except Exception as e:
        app.logger.error(f'Error creating trip location: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-locations/<int:location_id>', methods=['PATCH'])
def update_trip_location(location_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        payload = {}
        for field in ('name', 'start_date', 'end_date', 'notes', 'sort_order'):
            if field in data:
                if field == 'sort_order':
                    payload[field] = int(data[field] or 0)
                elif field == 'name':
                    payload[field] = (data.get('name') or '').strip()
                elif field in ('start_date', 'end_date'):
                    payload[field] = data.get(field) or None
                else:
                    payload[field] = (data.get(field) or '').strip() or None
        if not payload:
            return jsonify({'error': 'No fields to update'}), 400
        r = supabase.table('ha_trip_locations').update(payload).eq('id', location_id).execute()
        rows = r.data or []
        return jsonify(_trip_row_dates(rows[0] if rows else payload)), 200
    except Exception as e:
        app.logger.error(f'Error updating trip location {location_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-locations/<int:location_id>', methods=['DELETE'])
def delete_trip_location(location_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_trip_locations').delete().eq('id', location_id).execute()
        return jsonify({'ok': True}), 200
    except Exception as e:
        app.logger.error(f'Error deleting trip location {location_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-stays', methods=['POST'], strict_slashes=False)
def create_trip_stay():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        trip_id = data.get('trip_id')
        title = (data.get('title') or '').strip()
        if not trip_id or not title:
            return jsonify({'error': 'trip_id and title are required'}), 400
        stay_type = (data.get('stay_type') or 'other').strip().lower()
        if stay_type not in STAY_TYPES:
            stay_type = 'other'
        status = (data.get('status') or 'considering').strip().lower()
        if status not in STAY_STATUSES:
            status = 'considering'
        loc_id = data.get('location_id')
        payload = {
            'trip_id': int(trip_id),
            'location_id': int(loc_id) if loc_id not in (None, '', 0) else None,
            'location_name': (data.get('location_name') or '').strip() or None,
            'title': title,
            'link': (data.get('link') or '').strip() or None,
            'image_url': (data.get('image_url') or '').strip() or None,
            'stay_type': stay_type,
            'price': (data.get('price') or '').strip() or None,
            'check_in_date': (data.get('check_in_date') or '').strip() or None,
            'check_out_date': (data.get('check_out_date') or '').strip() or None,
            'pros': (data.get('pros') or '').strip() or None,
            'cons': (data.get('cons') or '').strip() or None,
            'notes': (data.get('notes') or '').strip() or None,
            'status': status,
            'sort_order': int(data.get('sort_order') or 0),
        }
        r = supabase.table('ha_trip_stays').insert(payload).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f'Error creating trip stay: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-stays/<int:stay_id>', methods=['PATCH'])
def update_trip_stay(stay_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        payload = {}
        str_fields = ('title', 'link', 'price', 'pros', 'cons', 'notes', 'image_url')
        for field in str_fields:
            if field in data:
                payload[field] = (data.get(field) or '').strip() or None
        for date_field in ('check_in_date', 'check_out_date'):
            if date_field in data:
                val = (data.get(date_field) or '').strip()
                payload[date_field] = val or None
        if 'stay_type' in data:
            st = (data.get('stay_type') or 'other').strip().lower()
            payload['stay_type'] = st if st in STAY_TYPES else 'other'
        if 'status' in data:
            st = (data.get('status') or 'considering').strip().lower()
            payload['status'] = st if st in STAY_STATUSES else 'considering'
        if 'location_id' in data:
            loc = data.get('location_id')
            payload['location_id'] = int(loc) if loc not in (None, '', 0) else None
        if 'location_name' in data:
            payload['location_name'] = (data.get('location_name') or '').strip() or None
        if 'sort_order' in data:
            payload['sort_order'] = int(data.get('sort_order') or 0)
        if not payload:
            return jsonify({'error': 'No fields to update'}), 400
        r = supabase.table('ha_trip_stays').update(payload).eq('id', stay_id).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 200
    except Exception as e:
        app.logger.error(f'Error updating trip stay {stay_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-stays/<int:stay_id>', methods=['DELETE'])
def delete_trip_stay(stay_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_trip_stays').delete().eq('id', stay_id).execute()
        return jsonify({'ok': True}), 200
    except Exception as e:
        app.logger.error(f'Error deleting trip stay {stay_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-packing', methods=['POST'], strict_slashes=False)
def create_trip_packing_item():
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        trip_id = data.get('trip_id')
        name = (data.get('name') or '').strip()
        if not trip_id or not name:
            return jsonify({'error': 'trip_id and name are required'}), 400
        bag = (data.get('bag') or 'suitcase').strip().lower()
        if bag not in PACKING_BAGS:
            bag = 'suitcase'
        payload = {
            'trip_id': int(trip_id),
            'name': name,
            'bag': bag,
            'person': _normalize_packing_person(data.get('person')),
            'packed': bool(data.get('packed')),
            'sort_order': int(data.get('sort_order') or 0),
        }
        r = supabase.table('ha_trip_packing_items').insert(payload).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 201
    except Exception as e:
        app.logger.error(f'Error creating packing item: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-packing/<int:item_id>', methods=['PATCH'])
def update_trip_packing_item(item_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        data = request.get_json() or {}
        payload = {}
        if 'name' in data:
            payload['name'] = (data.get('name') or '').strip()
        if 'bag' in data:
            bag = (data.get('bag') or 'suitcase').strip().lower()
            payload['bag'] = bag if bag in PACKING_BAGS else 'suitcase'
        if 'person' in data:
            payload['person'] = _normalize_packing_person(data.get('person'))
        if 'packed' in data:
            payload['packed'] = bool(data.get('packed'))
        if 'sort_order' in data:
            payload['sort_order'] = int(data.get('sort_order') or 0)
        if not payload:
            return jsonify({'error': 'No fields to update'}), 400
        r = supabase.table('ha_trip_packing_items').update(payload).eq('id', item_id).execute()
        rows = r.data or []
        return jsonify(rows[0] if rows else payload), 200
    except Exception as e:
        app.logger.error(f'Error updating packing item {item_id}: {e}')
        return jsonify({'error': str(e)}), 500


@app.route('/api/trip-packing/<int:item_id>', methods=['DELETE'])
def delete_trip_packing_item(item_id):
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        supabase.table('ha_trip_packing_items').delete().eq('id', item_id).execute()
        return jsonify({'ok': True}), 200
    except Exception as e:
        app.logger.error(f'Error deleting packing item {item_id}: {e}')
        return jsonify({'error': str(e)}), 500


def _packing_template_row_key(name, bag):
    bag_norm = bag if bag in PACKING_BAGS else 'suitcase'
    return ((name or '').strip().lower(), bag_norm)


def _sync_trip_packing_template(trip_id):
    """Ensure every holiday list item exists with default hand/suitcase selection."""
    existing_r = supabase.table('ha_trip_packing_items').select('*').eq('trip_id', trip_id).execute()
    rows = [dict(x) for x in (existing_r.data or [])]
    by_name = {}
    for row in rows:
        key = (row.get('name') or '').strip().lower()
        if key:
            by_name[key] = row

    template_names = {(item.get('name') or '').strip().lower() for item in TRIP_PACKING_TEMPLATE}

    for row in rows:
        key = (row.get('name') or '').strip().lower()
        canonical = PACKING_TEMPLATE_NAME_ALIASES.get(key)
        if canonical and canonical.lower() not in by_name and canonical.lower() in template_names:
            supabase.table('ha_trip_packing_items').update({'name': canonical}).eq('id', row['id']).execute()
            del by_name[key]
            by_name[canonical.lower()] = {**row, 'name': canonical}

    existing_r = supabase.table('ha_trip_packing_items').select('*').eq('trip_id', trip_id).execute()
    by_key = {}
    for row in (existing_r.data or []):
        name = (row.get('name') or '').strip()
        if not name:
            continue
        bag = row.get('bag') or 'suitcase'
        by_key[_packing_template_row_key(name, bag)] = dict(row)

    added = 0
    updated = 0
    to_insert = []
    for idx, item in enumerate(TRIP_PACKING_TEMPLATE):
        name = (item.get('name') or '').strip()
        if not name:
            continue
        bag = item.get('bag') or 'suitcase'
        if bag not in PACKING_BAGS:
            bag = 'suitcase'
        person = _normalize_packing_person(item.get('person'))
        key = _packing_template_row_key(name, bag)
        existing = by_key.get(key)
        if existing:
            patch = {}
            if existing.get('bag') != bag:
                patch['bag'] = bag
            if _normalize_packing_person(existing.get('person')) != person:
                patch['person'] = person
            if existing.get('sort_order') != idx:
                patch['sort_order'] = idx
            if patch:
                supabase.table('ha_trip_packing_items').update(patch).eq('id', existing['id']).execute()
                updated += 1
            continue
        to_insert.append({
            'trip_id': trip_id,
            'name': name,
            'bag': bag,
            'person': person,
            'packed': False,
            'sort_order': idx,
        })

    if to_insert:
        r = supabase.table('ha_trip_packing_items').insert(to_insert).execute()
        added = len(r.data or [])
    return {'added': added, 'updated': updated}


@app.route('/api/trips/<int:trip_id>/packing-template', methods=['POST'])
def seed_trip_packing_template(trip_id):
    """Add/sync default holiday packing items with hand luggage vs suitcase defaults."""
    if not supabase:
        return jsonify({'error': 'Database not available'}), 503
    try:
        result = _sync_trip_packing_template(trip_id)
        pack_r = supabase.table('ha_trip_packing_items').select('*').eq('trip_id', trip_id).order('sort_order').order('id').execute()
        result['items'] = pack_r.data or []
        status = 201 if result['added'] else 200
        return jsonify(result), status
    except Exception as e:
        app.logger.error(f'Error seeding packing template for trip {trip_id}: {e}')
        if _is_packing_table_missing(e):
            return jsonify({
                'error': 'Packing list table missing in Supabase. Run tables/ha_travel_packing.sql in the SQL Editor, then reload.',
                'code': 'packing_table_missing',
            }), 503
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=os.getenv('FLASK_ENV') == 'development')
