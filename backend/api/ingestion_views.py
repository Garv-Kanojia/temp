import csv
import io
import json
import os
import re

import requests as http_requests
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from core.supabase_client import get_client

try:
    import openpyxl
    _XLSX_AVAILABLE = True
except ImportError:
    _XLSX_AVAILABLE = False

try:
    import gspread
    from google.oauth2.service_account import Credentials as GoogleCredentials
    _GSPREAD_AVAILABLE = True
except ImportError:
    _GSPREAD_AVAILABLE = False


# ---------------------------------------------------------------------------
# Google Sheets helpers
# ---------------------------------------------------------------------------

def _extract_sheet_id(url: str) -> str | None:
    m = re.search(r'/spreadsheets/d/([a-zA-Z0-9_-]+)', url)
    return m.group(1) if m else None


def _export_csv_url(sheet_id: str, gid: str = '0') -> str:
    return f'https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}'


def _read_sheet_as_rows(url: str):
    """Read a public Google Sheet and return (headers, list-of-dicts)."""
    sheet_id = _extract_sheet_id(url)
    if not sheet_id:
        raise ValueError('Invalid Google Sheets URL')
    csv_url = _export_csv_url(sheet_id)
    resp = http_requests.get(csv_url, timeout=30, allow_redirects=True)
    if resp.status_code != 200:
        raise ValueError(f'Could not fetch sheet (HTTP {resp.status_code}). Make sure the sheet is publicly accessible.')
    content = resp.content.decode('utf-8-sig')
    reader = csv.DictReader(io.StringIO(content))
    rows = list(reader)
    headers = list(reader.fieldnames) if reader.fieldnames else []
    return headers, rows


def _append_rows_to_master_sheet(master_url: str, rows: list[dict]) -> tuple[bool, str]:
    """Append rows to the master Google Sheet using a service account.
    Returns (success: bool, error_message: str).
    """
    if not _GSPREAD_AVAILABLE:
        return False, 'gspread library is not installed; cannot write to Google Sheets'
    sa_json_path = os.environ.get('GOOGLE_SERVICE_ACCOUNT_JSON')
    if not sa_json_path:
        return False, 'GOOGLE_SERVICE_ACCOUNT_JSON is not configured; rows saved to database only'
    try:
        scopes = ['https://www.googleapis.com/auth/spreadsheets']
        try:
            creds = GoogleCredentials.from_service_account_file(sa_json_path, scopes=scopes)
        except Exception:
            # Try treating the env var as JSON content directly
            creds = GoogleCredentials.from_service_account_info(json.loads(sa_json_path), scopes=scopes)
        gc = gspread.authorize(creds)
        spreadsheet = gc.open_by_url(master_url)
        worksheet = spreadsheet.get_worksheet(0)
        if not rows:
            return True, ''
        existing_headers = worksheet.row_values(1)
        append_values = []
        for row in rows:
            append_values.append([row.get(h, '') for h in existing_headers])
        worksheet.append_rows(append_values, value_input_option='USER_ENTERED')
        return True, ''
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# CSV / Excel file parsing
# ---------------------------------------------------------------------------

def _parse_csv_bytes(content: bytes) -> tuple[list, list]:
    """Return (headers, list-of-dicts) from CSV bytes."""
    text = content.decode('utf-8-sig')
    reader = csv.DictReader(io.StringIO(text))
    rows = list(reader)
    headers = list(reader.fieldnames) if reader.fieldnames else []
    return headers, rows


def _parse_xlsx_bytes(content: bytes) -> tuple[list, list]:
    """Return (headers, list-of-dicts) from xlsx bytes."""
    if not _XLSX_AVAILABLE:
        raise ValueError('openpyxl is required to parse Excel files')
    wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.active
    all_rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not all_rows:
        return [], []
    headers = [str(h).strip() if h is not None else '' for h in all_rows[0]]
    rows = []
    for raw_row in all_rows[1:]:
        if not any(v is not None for v in raw_row):
            continue
        rows.append({headers[i]: (str(raw_row[i]).strip() if raw_row[i] is not None else '') for i in range(len(headers))})
    return headers, rows


def _normalise_row(row: dict) -> dict:
    """Lower-case + underscore-normalise keys; keep values as-is."""
    return {re.sub(r'\s+', '_', k.strip().lower()): v for k, v in row.items() if k.strip()}


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@csrf_exempt
def set_master_sheet(request, position_name):
    """PATCH /api/jobs/<position_name>/master-sheet/
    Set the master Google Sheet URL (one-time). Reads headers for available_fields.
    Rows are NOT imported here — they are fetched live at Hard Bound trigger time.
    """
    if request.method != 'PATCH':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    sb = get_client()

    job_resp = sb.table('jobs').select('*').eq('position_name', position_name).execute()
    if not job_resp.data:
        return JsonResponse({'error': 'Job not found'}, status=404)
    job = job_resp.data[0]

    if job.get('master_sheet'):
        return JsonResponse({'error': 'Master sheet is already set and cannot be changed'}, status=400)

    data = json.loads(request.body)
    master_url = (data.get('master_sheet') or '').strip()
    if not master_url:
        return JsonResponse({'error': 'master_sheet URL is required'}, status=400)
    if not _extract_sheet_id(master_url):
        return JsonResponse({'error': 'Invalid Google Sheets URL'}, status=400)

    try:
        headers, _rows = _read_sheet_as_rows(master_url)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    available_fields = {'fields': headers}

    updated = sb.table('jobs').update({
        'master_sheet': master_url,
        'available_fields': available_fields,
        'master_previous_processed_length': 0,
    }).eq('position_name', position_name).execute()

    return JsonResponse(updated.data[0])


@csrf_exempt
def append_data(request, position_name):
    """POST /api/jobs/<position_name>/append-data/
    Upload a CSV file whose rows are stored in the csv_file_data buffer table.
    Rows are consumed (moved to candidates) at Hard Bound trigger time.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    sb = get_client()

    job_resp = sb.table('jobs').select('position_name').eq('position_name', position_name).execute()
    if not job_resp.data:
        return JsonResponse({'error': 'Job not found'}, status=404)

    uploaded = request.FILES.get('file')
    if not uploaded:
        return JsonResponse({'error': 'No file provided'}, status=400)

    name = uploaded.name.lower()
    if not name.endswith('.csv'):
        return JsonResponse({'error': 'Only .csv files are accepted'}, status=400)

    try:
        _headers, raw_rows = _parse_csv_bytes(uploaded.read())
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    if not raw_rows:
        return JsonResponse({'error': 'No data rows found in the CSV'}, status=400)

    records = []
    for row in raw_rows:
        if not any(str(v).strip() for v in row.values()):
            continue
        records.append({
            'job_position_name': position_name,
            'data': _normalise_row(row),
        })

    if not records:
        return JsonResponse({'error': 'No valid rows found in the CSV'}, status=400)

    from datetime import datetime, timezone
    sb.table('csv_file_data').insert(records).execute()
    sb.table('jobs').update({
        'last_csv_entry': datetime.now(timezone.utc).isoformat(),
    }).eq('position_name', position_name).execute()

    # Return updated pending count
    csv_resp = sb.table('csv_file_data').select('id').eq('job_position_name', position_name).execute()
    return JsonResponse({
        'rows_imported': len(records),
        'csv_pending_count': len(csv_resp.data or []),
    }, status=201)


@csrf_exempt
def list_candidates(request, position_name):
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    sb = get_client()
    resp = (
        sb.table('candidates')
        .select('*')
        .eq('job_position_name', position_name)
        .order('id', desc=False)
        .execute()
    )
    return JsonResponse(resp.data, safe=False)
