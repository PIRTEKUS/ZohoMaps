import requests
import os
import time
from configparser import ConfigParser
from urllib.parse import urlencode

config = ConfigParser()
config.read('config.ini')

# Read secrets from environment variables first (injected by systemd).
# Fall back to config.ini for backward-compatibility during development.
# All config[] accesses use a safe fallback so the app starts even when
# config.ini is absent (e.g. AWS deployments that use only env vars).
_zoho_cfg = config['ZOHO'] if config.has_section('ZOHO') else {}
_app_cfg  = config['APP']  if config.has_section('APP')  else {}

ZOHO_CLIENT_ID = os.environ.get('ZOHO_CLIENT_ID') or _zoho_cfg.get('client_id', '')
ZOHO_CLIENT_SECRET = os.environ.get('ZOHO_CLIENT_SECRET') or _zoho_cfg.get('client_secret', '')

# Support comma-separated list of redirect URIs (e.g. IP + DNS)
_raw_redirect_uris = os.environ.get('ZOHO_REDIRECT_URI', '') or _zoho_cfg.get('redirect_uri', '')
ZOHO_REDIRECT_URIS = [u.strip() for u in _raw_redirect_uris.split(',') if u.strip()]
ZOHO_REDIRECT_URI = ZOHO_REDIRECT_URIS[0] if ZOHO_REDIRECT_URIS else ''

ZOHO_ACCOUNTS_URL = os.environ.get('ZOHO_ACCOUNTS_URL', '') or _zoho_cfg.get('accounts_url', 'https://accounts.zoho.com')
ZOHO_API_URL = os.environ.get('ZOHO_API_URL', '') or _zoho_cfg.get('api_url', 'https://www.zohoapis.com')

def get_matching_redirect_uri(request_host_url: str) -> str:
    """Return the configured redirect URI whose base URL best matches the incoming request host.
    Falls back to the first URI if no match found."""
    # Normalise — strip trailing slash
    host = request_host_url.rstrip('/')
    for uri in ZOHO_REDIRECT_URIS:
        # Compare scheme+host portion only (ignore path)
        from urllib.parse import urlparse
        parsed_uri = urlparse(uri)
        uri_base = f"{parsed_uri.scheme}://{parsed_uri.netloc}"
        if host.startswith(uri_base) or uri_base.startswith(host):
            return uri
    # Fallback: return first URI
    return ZOHO_REDIRECT_URI

def get_authorization_url(redirect_uri: str = None, state: str = None):
    uri = redirect_uri or ZOHO_REDIRECT_URI
    params = {
        # AaaServer.profile.Read allows /oauth/user/info fallback for team users
        # ZohoCRM.org.READ is required for /crm/v3/org and /crm/v6/org endpoints
        'scope': 'ZohoCRM.modules.all,ZohoCRM.settings.all,ZohoCRM.users.READ,ZohoCRM.org.READ,AaaServer.profile.Read',
        'client_id': ZOHO_CLIENT_ID,
        'response_type': 'code',
        'access_type': 'offline',
        'redirect_uri': uri,
        'prompt': 'consent'
    }
    if state:
        params['state'] = state
    return f"{ZOHO_ACCOUNTS_URL}/oauth/v2/auth?{urlencode(params)}"

def exchange_code_for_token(code, redirect_uri: str = None):
    uri = redirect_uri or ZOHO_REDIRECT_URI
    data = {
        'grant_type': 'authorization_code',
        'client_id': ZOHO_CLIENT_ID,
        'client_secret': ZOHO_CLIENT_SECRET,
        'redirect_uri': uri,
        'code': code
    }
    try:
        response = requests.post(f"{ZOHO_ACCOUNTS_URL}/oauth/v2/token", data=data, timeout=15)
        if response.status_code != 200:
            print(f"[ZOHO API ERROR] exchange_code_for_token returned status {response.status_code}: {response.text[:500]}")
        return response.json()
    except Exception as e:
        print(f"[ZOHO API ERROR] exchange_code_for_token exception: {e}")
        status_str = f"HTTP {response.status_code}" if 'response' in locals() else "Connection Error"
        err_msg = ""
        if 'response' in locals():
            try:
                err_msg = f": {response.text[:200]}"
            except:
                pass
        return {'error': f"{status_str}{err_msg} ({e})"}

def refresh_access_token(refresh_token):
    data = {
        'grant_type': 'refresh_token',
        'client_id': ZOHO_CLIENT_ID,
        'client_secret': ZOHO_CLIENT_SECRET,
        'refresh_token': refresh_token
    }
    try:
        response = requests.post(f"{ZOHO_ACCOUNTS_URL}/oauth/v2/token", data=data, timeout=15)
        if response.status_code != 200:
            print(f"[ZOHO API ERROR] refresh_access_token returned status {response.status_code}: {response.text[:500]}")
        return response.json()
    except Exception as e:
        print(f"[ZOHO API ERROR] refresh_access_token exception: {e}")
        status_str = f"HTTP {response.status_code}" if 'response' in locals() else "Connection Error"
        err_msg = ""
        if 'response' in locals():
            try:
                err_msg = f": {response.text[:200]}"
            except:
                pass
        return {'error': f"{status_str}{err_msg} ({e})"}

def revoke_token(token):
    """Revoke a refresh or access token at Zoho's accounts server.
    This forces a full consent screen on next login so NEW SCOPES are picked up.
    IMPORTANT: Without revoking, Zoho keeps issuing tokens with OLD, limited scopes
    even if the user clicks logout and logs back in. Always revoke on logout."""
    data = {'token': token}
    response = requests.post(f"{ZOHO_ACCOUNTS_URL}/oauth/v2/token/revoke", data=data, timeout=10)
    return response.status_code == 200

def fetch_module_records(module_name, access_token, fields=None, page=1, page_token=None,
                         modified_since=None, ids=None, sort_by=None, sort_order=None):
    headers = {
        'Authorization': f'Zoho-oauthtoken {access_token}'
    }
    if modified_since:
        headers['If-Modified-Since'] = str(modified_since)

    params = {}
    if ids:
        params['ids'] = ','.join(str(i) for i in ids)
    else:
        params['per_page'] = 200  # Max per page
        if page_token:
            params['page_token'] = page_token
        else:
            params['page'] = page
        if sort_by:
            params['sort_by'] = sort_by
        if sort_order:
            params['sort_order'] = sort_order

    if fields:
        params['fields'] = ','.join(fields)

    url = f"{ZOHO_API_URL}/crm/v3/{module_name}"
    for attempt in range(3):
        try:
            response = requests.get(url, headers=headers, params=params, timeout=25)
            if response.status_code in (204, 304) or not response.content:
                if response.status_code in (200, 204, 304):
                    return {'data': [], 'info': {'more_records': False}}
                return {'status': 'error', 'code': f'HTTP_{response.status_code}',
                        'message': f'Empty HTTP {response.status_code} response for {module_name}'}
            if response.status_code != 200:
                print(f"[ZOHO API ERROR] fetch_module_records for {module_name} failed. Code: {response.status_code}. Response: {response.text}")
            return response.json()
        except requests.exceptions.RequestException as e:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"[ZOHO API NETWORK ERROR] fetch_module_records attempt {attempt+1} failed for {module_name}: {e}")
            raise e


def fetch_deleted_records(module_name, access_token, modified_since=None, page=1, per_page=200):
    """Fetch deleted CRM record IDs (both recycle bin and permanently deleted).
    Uses existing ZohoCRM.modules.all scope — no additional OAuth scopes required.
    """
    headers = {
        'Authorization': f'Zoho-oauthtoken {access_token}'
    }
    if modified_since:
        headers['If-Modified-Since'] = str(modified_since)

    params = {
        'type': 'all',
        'page': page,
        'per_page': per_page,
    }
    url = f"{ZOHO_API_URL}/crm/v3/{module_name}/deleted"
    for attempt in range(3):
        try:
            response = requests.get(url, headers=headers, params=params, timeout=20)
            if response.status_code in (204, 304) or not response.content:
                if response.status_code in (200, 204, 304):
                    return {'data': [], 'info': {'more_records': False}}
                return {'status': 'error', 'code': f'HTTP_{response.status_code}',
                        'message': f'Empty HTTP {response.status_code} response for {module_name}/deleted'}
            if response.status_code != 200:
                print(f"[ZOHO API ERROR] fetch_deleted_records for {module_name} failed. Code: {response.status_code}. Response: {response.text[:300]}")
            return response.json()
        except requests.exceptions.RequestException as e:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"[ZOHO API NETWORK ERROR] fetch_deleted_records attempt {attempt+1} failed for {module_name}: {e}")
            raise e

def fetch_single_record(module_name, record_id, access_token, fields=None):
    headers = {'Authorization': f'Zoho-oauthtoken {access_token}'}
    url = f"{ZOHO_API_URL}/crm/v3/{module_name}/{record_id}"
    params = {}
    if fields:
        params['fields'] = ",".join(fields)
    response = requests.get(url, headers=headers, params=params, timeout=10)
    if not response.content:
        return {'status': 'error', 'code': 'EMPTY_RESPONSE',
                'message': f'Zoho returned HTTP {response.status_code} with empty body for {module_name}/{record_id}'}
    try:
        return response.json()
    except Exception as e:
        return {'status': 'error', 'code': 'INVALID_JSON',
                'message': f'Zoho returned HTTP {response.status_code}: {response.text[:200]}'}

def fetch_module_metadata(access_token):
    headers = {
        'Authorization': f'Zoho-oauthtoken {access_token}'
    }
    url = f"{ZOHO_API_URL}/crm/v3/settings/modules"
    response = requests.get(url, headers=headers, timeout=10)
    return response.json()

def fetch_module_fields(module_name, access_token):
    headers = {'Authorization': f'Zoho-oauthtoken {access_token}'}
    url = f"{ZOHO_API_URL}/crm/v3/settings/fields"
    params = {'module': module_name}
    response = requests.get(url, headers=headers, params=params, timeout=10)
    if not response.content:
        return {}
    try:
        return response.json()
    except Exception:
        return {}

def fetch_org_metadata(access_token):
    headers = {'Authorization': f'Zoho-oauthtoken {access_token}'}
    url = f"{ZOHO_API_URL}/crm/v6/org"
    response = requests.get(url, headers=headers, timeout=8)
    return response.json()

def fetch_org_metadata_v3(access_token):
    """Fallback: try the v3 org endpoint if v6 fails."""
    headers = {'Authorization': f'Zoho-oauthtoken {access_token}'}
    url = f"{ZOHO_API_URL}/crm/v3/org"
    response = requests.get(url, headers=headers, timeout=8)
    return response.json()

def search_records(module_name, criteria, access_token, fields=None, page=1, page_token=None):
    headers = {
        'Authorization': f'Zoho-oauthtoken {access_token}'
    }
    url = f"{ZOHO_API_URL}/crm/v3/{module_name}/search"
    params = {'criteria': criteria, 'per_page': 200}
    if page_token:
        params['page_token'] = page_token
    else:
        params['page'] = page
        
    if fields:
        params['fields'] = ",".join(fields)
    for attempt in range(3):
        try:
            response = requests.get(url, headers=headers, params=params, timeout=20)
            if response.status_code == 200:
                return response.json()
            if response.status_code != 204:
                print(f"[ZOHO API ERROR] search_records for {module_name} failed. Code: {response.status_code}. Response: {response.text}")
            return {'data': []}
        except requests.exceptions.RequestException as e:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"[ZOHO API NETWORK ERROR] search_records attempt {attempt+1} failed for {module_name}: {e}")
            return {'data': []}

def coql_query(select_query, access_token):
    """Execute a COQL (CRM Object Query Language) query.
    Unlike the search/list endpoints, COQL returns multiuserlookup field values.
    Endpoint: POST /crm/v5/coql
    Returns the parsed JSON response, or {'data': []} on error.
    """
    headers = {
        'Authorization': f'Zoho-oauthtoken {access_token}',
        'Content-Type': 'application/json'
    }
    url = f"{ZOHO_API_URL}/crm/v5/coql"
    try:
        response = requests.post(url, headers=headers,
                                 json={'select_query': select_query}, timeout=25)
        if response.status_code == 200 and response.content:
            return response.json()
        if response.status_code not in (200, 204):
            print(f"[ZOHO COQL ERROR] Status {response.status_code}: {response.text[:300]}")
    except Exception as e:
        print(f"[ZOHO COQL EXCEPTION] {e}")
    return {'data': []}


def coql_query_strict(select_query, access_token):
    """Execute a COQL query for sync/reconciliation sweeps where API errors must NOT
    be mistaken for an empty page (204 No Content).
    Returns {'data': [...], 'info': {...}} on 200/204, or {'status': 'error', 'code': ...} on error.
    """
    headers = {
        'Authorization': f'Zoho-oauthtoken {access_token}',
        'Content-Type': 'application/json'
    }
    url = f"{ZOHO_API_URL}/crm/v5/coql"
    for attempt in range(3):
        try:
            response = requests.post(url, headers=headers,
                                     json={'select_query': select_query}, timeout=30)
            if response.status_code == 204:
                return {'data': [], 'info': {'more_records': False}}
            if response.status_code == 200 and response.content:
                return response.json()
            print(f"[ZOHO COQL ERROR] Status {response.status_code}: {response.text[:300]}")
            if response.content:
                try:
                    err_json = response.json()
                    if isinstance(err_json, dict):
                        err_json.setdefault('status', 'error')
                        err_json.setdefault('code', f'HTTP_{response.status_code}')
                        return err_json
                except Exception:
                    pass
            return {'status': 'error', 'code': f'HTTP_{response.status_code}',
                    'message': response.text[:200] if response.content else f'HTTP {response.status_code}'}
        except requests.exceptions.RequestException as e:
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            print(f"[ZOHO COQL NETWORK ERROR] attempt {attempt+1} failed: {e}")
            return {'status': 'error', 'code': 'NETWORK_ERROR', 'message': str(e)}

def fetch_user_info(access_token):
    """
    Fetch current user info.
    Primary: CRM /users API (admins + orgs that grant ZohoCRM.users.READ).
    Fallback: Zoho Accounts OAuth profile endpoint — works for ALL Zoho users
              (requires AaaServer.profile.Read scope in the OAuth grant).
    Returns a normalised dict with a 'users' list to keep app.py logic unchanged.
    """
    headers = {'Authorization': f'Zoho-oauthtoken {access_token}'}

    # --- Primary: CRM Users API ---
    crm_url = f"{ZOHO_API_URL}/crm/v3/users?type=CurrentUser"
    try:
        resp = requests.get(crm_url, headers=headers, timeout=8)
        data = resp.json()
        if data.get('status') != 'error' and 'users' in data:
            return data
        print(f"[zoho_api] CRM users API failed: {data.get('code')} - trying accounts fallback")
    except Exception as e:
        print(f"[zoho_api] CRM users API exception: {e} - trying accounts fallback")

    # --- Fallback: Zoho Accounts OAuth profile ---
    profile_url = f"{ZOHO_ACCOUNTS_URL}/oauth/user/info"
    try:
        resp = requests.get(profile_url, headers=headers, timeout=8)
        print(f"[zoho_api] Accounts profile response [{resp.status_code}]: {resp.text[:300]}")
        profile = resp.json()
        if 'Email' in profile or 'Display_Name' in profile:
            full_name = profile.get('Display_Name') or (
                f"{profile.get('First_Name', '')} {profile.get('Last_Name', '')}".strip()
            )
            user_email = (profile.get('Email') or '').lower().strip()
            zauid = str(profile.get('ZAUID') or profile.get('ZUID') or '').strip()
            # Always prefer user_email over ZAUID as the fallback identifier:
            # ZAUID is a Zoho Accounts ID (not a Zoho CRM User ID), so returning email
            # allows app.py to deterministically resolve the user's real 19-digit CRM ID.
            user_id = user_email or zauid or 'unknown'
            return {
                'users': [{
                    'id': str(user_id),
                    'email': user_email,
                    'zuid': zauid,
                    'full_name': full_name,
                    'last_name': profile.get('Last_Name', ''),
                    'profile': {'name': 'Standard', 'id': 'standard'}
                }]
            }
        print(f"[zoho_api] Accounts profile missing expected fields: {list(profile.keys())}")
    except Exception as e:
        print(f"[zoho_api] Accounts profile exception: {e}")

    return {'code': 'NO_PERMISSION', 'message': 'Could not fetch user info from any endpoint', 'status': 'error'}
