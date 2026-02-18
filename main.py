from flask import Flask, request, jsonify, redirect, session, render_template_string
import os
import logging
from datetime import datetime, timedelta
from google.cloud import bigquery
import requests
from functools import wraps
import hashlib
import secrets

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', secrets.token_hex(32))
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Environment variables
SMAREGI_CLIENT_ID = os.getenv('SMAREGI_CLIENT_ID')
SMAREGI_CLIENT_SECRET = os.getenv('SMAREGI_CLIENT_SECRET', '')
SMAREGI_CONTRACT_ID = os.getenv('SMAREGI_CONTRACT_ID')
PROJECT_ID = os.getenv('GCP_PROJECT')
DATASET_ID = os.getenv('BIGQUERY_DATASET', 'revision_system')
TABLE_ID = os.getenv('BIGQUERY_TABLE', 'timecard_data')

# Smaregi API endpoints
SMAREGI_AUTH_URL = 'https://id.smaregi.jp/authorize'
SMAREGI_TOKEN_URL = 'https://id.smaregi.jp/app/{contract_id}/token'
SMAREGI_API_BASE = 'https://api.smaregi.dev/{contract_id}/pos'

# BigQuery client
bq_client = bigquery.Client(project=PROJECT_ID) if PROJECT_ID else None

def require_auth(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'access_token' not in session:
            return redirect('/login')
        return f(*args, **kwargs)
    return decorated_function

@app.route('/')
def index():
    html = '''
    <!DOCTYPE html>
    <html>
    <head>
        <title>随時改定システム</title>
        <meta charset="utf-8">
    </head>
    <body>
        <h1>随時改定（月額変更届）自動化システム</h1>
        <p>スマレジ・タイムカードAPIと連携し、月額変更届を自動化します。</p>
        {% if authenticated %}
            <p>認証済み</p>
            <a href="/timecard">タイムカードデータ取得</a> | 
            <a href="/report">レポート</a> |
            <a href="/logout">ログアウト</a>
        {% else %}
            <a href="/login">ログイン</a>
        {% endif %}
    </body>
    </html>
    '''
    return render_template_string(html, authenticated='access_token' in session)

@app.route('/login')
def login():
    state = hashlib.sha256(os.urandom(1024)).hexdigest()
    session['oauth_state'] = state
    
    redirect_uri = request.url_root.rstrip('/') + '/oauth/callback'
    auth_url = f"{SMAREGI_AUTH_URL}?response_type=code&client_id={SMAREGI_CLIENT_ID}&redirect_uri={redirect_uri}&state={state}&scope=pos.timecard:read"
    
    return redirect(auth_url)

@app.route('/oauth/callback')
def oauth_callback():
    code = request.args.get('code')
    state = request.args.get('state')
    
    if state != session.get('oauth_state'):
        return jsonify({'error': 'Invalid state'}), 400
    
    # Exchange code for token
    token_url = SMAREGI_TOKEN_URL.format(contract_id=SMAREGI_CONTRACT_ID)
    redirect_uri = request.url_root.rstrip('/') + '/oauth/callback'
    
    data = {
        'grant_type': 'authorization_code',
        'code': code,
        'client_id': SMAREGI_CLIENT_ID,
        'client_secret': SMAREGI_CLIENT_SECRET,
        'redirect_uri': redirect_uri
    }
    
    try:
        response = requests.post(token_url, data=data)
        response.raise_for_status()
        token_data = response.json()
        
        session['access_token'] = token_data.get('access_token')
        session['refresh_token'] = token_data.get('refresh_token')
        
        return redirect('/')
    except Exception as e:
        logger.error(f"Token exchange error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/')

@app.route('/timecard')
@require_auth
def timecard():
    try:
        # Fetch timecard data from Smaregi API
        api_url = f"{SMAREGI_API_BASE.format(contract_id=SMAREGI_CONTRACT_ID)}/timecard"
        headers = {
            'Authorization': f"Bearer {session['access_token']}",
            'Content-Type': 'application/json'
        }
        
        # Get data for last 3 months
        end_date = datetime.now()
        start_date = end_date - timedelta(days=90)
        
        params = {
            'date_from': start_date.strftime('%Y-%m-%d'),
            'date_to': end_date.strftime('%Y-%m-%d')
        }
        
        response = requests.get(api_url, headers=headers, params=params)
        response.raise_for_status()
        timecard_data = response.json()
        
        # Store in BigQuery
        if bq_client:
            table_ref = f"{PROJECT_ID}.{DATASET_ID}.{TABLE_ID}"
            errors = bq_client.insert_rows_json(table_ref, timecard_data.get('data', []))
            if errors:
                logger.error(f"BigQuery insert errors: {errors}")
        
        return jsonify({
            'status': 'success',
            'records': len(timecard_data.get('data', [])),
            'data': timecard_data
        })
        
    except Exception as e:
        logger.error(f"Timecard fetch error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/report')
@require_auth
def report():
    try:
        if not bq_client:
            return jsonify({'error': 'BigQuery not configured'}), 500
        
        query = f"""
        SELECT 
            employee_id,
            DATE_TRUNC(work_date, MONTH) as month,
            COUNT(*) as work_days,
            SUM(work_hours) as total_hours,
            AVG(work_hours) as avg_hours
        FROM `{PROJECT_ID}.{DATASET_ID}.{TABLE_ID}`
        WHERE work_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 3 MONTH)
        GROUP BY employee_id, month
        ORDER BY employee_id, month
        """
        
        query_job = bq_client.query(query)
        results = [dict(row) for row in query_job]
        
        return jsonify({
            'status': 'success',
            'data': results
        })
        
    except Exception as e:
        logger.error(f"Report generation error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/webhook', methods=['POST'])
def webhook():
    try:
        data = request.json
        logger.info(f"Webhook received: {data}")
        
        # Store webhook data
        if bq_client:
            table_ref = f"{PROJECT_ID}.{DATASET_ID}.webhook_events"
            bq_client.insert_rows_json(table_ref, [{
                'timestamp': datetime.now().isoformat(),
                'event_type': data.get('event_type'),
                'data': str(data)
            }])
        
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Webhook error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/callback', methods=['POST'])
def callback():
    # Handle contract notification callback
    try:
        data = request.json
        logger.info(f"Callback received: {data}")
        return jsonify({'status': 'ok'})
    except Exception as e:
        logger.error(f"Callback error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/health')
def health():
    return jsonify({
        'status': 'ok',
        'service': 'Revision System',
        'version': '1.0.0',
        'timestamp': datetime.now().isoformat()
    })

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port)
