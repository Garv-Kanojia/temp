import json
import threading

import requests as http_requests
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings

from core.supabase_client import get_client
from .notification_views import create_notification


# ---------------------------------------------------------------------------
# Fire-and-forget helper
# ---------------------------------------------------------------------------

def _send_to_hard_bound_analyzer(url: str, payload: dict):
    """POST payload to the hard-bound analyzer; swallow all errors."""
    try:
        http_requests.post(url, json=payload, timeout=10)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@csrf_exempt
def hard_bound_config(request, position_name):
    """GET/PATCH hard_bound_fields config stored on the job.

    GET  → { hard_bound_fields: [...], available_fields: [...] }
    PATCH → body { columns: [...] }  → saves to hard_bound_fields
    """
    sb = get_client()

    if request.method == 'GET':
        job_resp = sb.table('jobs').select(
            'hard_bound_fields, available_fields, master_sheet, master_previous_processed_length'
        ).eq('position_name', position_name).execute()
        if not job_resp.data:
            return JsonResponse({'error': 'Job not found'}, status=404)
        job = job_resp.data[0]

        hard_bound = job.get('hard_bound_fields') or []
        available_raw = job.get('available_fields') or {}
        master_sheet = job.get('master_sheet') or ''
        master_prev_len = int(job.get('master_previous_processed_length') or 0)

        # available_fields may be stored as {"fields": [...]} or a bare list
        if isinstance(available_raw, dict):
            available = available_raw.get('fields', [])
        elif isinstance(available_raw, list):
            available = available_raw
        else:
            available = []

        # Fall back: derive from first candidate's data keys if nothing stored
        if not available:
            cand_resp = (
                sb.table('candidates')
                .select('data')
                .eq('job_position_name', position_name)
                .limit(1)
                .execute()
            )
            if cand_resp.data:
                skip = {'resume_text', 'resume'}
                available = [k for k in (cand_resp.data[0].get('data') or {}).keys() if k not in skip]

        # Pending CSV rows buffered for next run
        csv_resp = sb.table('csv_file_data').select('id').eq(
            'job_position_name', position_name
        ).execute()
        csv_pending_count = len(csv_resp.data or [])

        # Live master sheet row count to compute new rows since last run
        master_new_count = 0
        if master_sheet:
            from .ingestion_views import _read_sheet_as_rows
            try:
                _hdrs, master_rows = _read_sheet_as_rows(master_sheet)
                master_new_count = max(0, len(master_rows) - master_prev_len)
            except Exception:
                master_new_count = -1  # signal to frontend: sheet unreadable

        return JsonResponse({
            'hard_bound_fields': hard_bound,
            'available_fields': available,
            'has_master_sheet': bool(master_sheet),
            'master_new_count': master_new_count,
            'csv_pending_count': csv_pending_count,
        })

    if request.method == 'PATCH':
        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, Exception):
            return JsonResponse({'error': 'Invalid JSON body'}, status=400)

        columns = body.get('columns')
        if not isinstance(columns, list):
            return JsonResponse({'error': '"columns" must be a list'}, status=400)

        resp = sb.table('jobs').update({'hard_bound_fields': columns}).eq(
            'position_name', position_name
        ).execute()
        if not resp.data:
            return JsonResponse({'error': 'Job not found'}, status=404)
        return JsonResponse({'hard_bound_fields': columns})

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@csrf_exempt
def get_columns(request, position_name):
    """Return available column names derived from the first candidate's data JSONB.

    Columns 'resume' and 'resume_text' are excluded — they are too large /
    not useful for threshold comparisons.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    sb = get_client()

    job_resp = sb.table('jobs').select('position_name').eq(
        'position_name', position_name
    ).execute()
    if not job_resp.data:
        return JsonResponse({'error': 'Job not found'}, status=404)

    resp = (
        sb.table('candidates')
        .select('data')
        .eq('job_position_name', position_name)
        .limit(1)
        .execute()
    )
    if not resp.data:
        return JsonResponse({'columns': []})

    data = resp.data[0].get('data', {})
    skip = {'resume_text', 'resume'}
    columns = [k for k in data.keys() if k not in skip]
    return JsonResponse({'columns': columns})


@csrf_exempt
def trigger_hard_bound(request, position_name):
    """Accept a hard-bound threshold configuration, collect new candidates from the
    master Google Sheet (rows after master_previous_processed_length) plus any rows
    buffered in csv_file_data, then fire-and-forget to the hard-bound analyzer.

    Expected JSON body:
    {
        "columns": [
            {"name": "gpa",     "type": "int",    "threshold": 7,   "comparison": "greater"},
            {"name": "college", "type": "string", "prompt": "Is this a top-tier college? Rate 1-10.",
             "threshold": 6}
        ]
    }
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, Exception):
        return JsonResponse({'error': 'Invalid JSON body'}, status=400)

    columns = body.get('columns', [])
    if not isinstance(columns, list) or not columns:
        return JsonResponse({'error': '"columns" must be a non-empty list'}, status=400)

    # Basic per-column validation
    for col in columns:
        if not isinstance(col, dict):
            return JsonResponse({'error': 'Each column entry must be an object'}, status=400)
        col_type = col.get('type')
        col_name = col.get('name', '')
        if col_type not in ('int', 'string', 'options', 'find'):
            return JsonResponse(
                {'error': f'Column "{col_name}" type must be "int", "string", "options", or "find"'},
                status=400,
            )
        if col_type == 'int':
            if col.get('comparison') not in ('greater', 'smaller', 'equal'):
                return JsonResponse(
                    {'error': f'Numeric column "{col_name}" must have comparison "greater", "smaller", or "equal"'},
                    status=400,
                )
            if col.get('threshold') is None:
                return JsonResponse(
                    {'error': f'Numeric column "{col_name}" must have a threshold value'},
                    status=400,
                )
        if col_type == 'string' and not col.get('prompt', '').strip():
            return JsonResponse(
                {'error': f'AI column "{col_name}" must have a non-empty prompt'},
                status=400,
            )
        if col_type == 'options':
            if not col.get('match_value', '').strip():
                return JsonResponse(
                    {'error': f'Options column "{col_name}" must have a match value'},
                    status=400,
                )
            if col.get('match_mode') not in ('equal', 'exclude'):
                return JsonResponse(
                    {'error': f'Options column "{col_name}" must have match_mode "equal" or "exclude"'},
                    status=400,
                )
        if col_type == 'find':
            if not col.get('search_text', '').strip():
                return JsonResponse(
                    {'error': f'Find column "{col_name}" must have a search text'},
                    status=400,
                )
            if col.get('position') not in ('starts_with', 'ends_with', 'contains'):
                return JsonResponse(
                    {'error': f'Find column "{col_name}" must have position "starts_with", "ends_with", or "contains"'},
                    status=400,
                )

    sb = get_client()

    job_resp = sb.table('jobs').select(
        'position_name, master_sheet, master_previous_processed_length'
    ).eq('position_name', position_name).execute()
    if not job_resp.data:
        return JsonResponse({'error': 'Job not found'}, status=404)

    job = job_resp.data[0]
    master_url = job.get('master_sheet', '') or ''
    master_prev_len = int(job.get('master_previous_processed_length') or 0)

    # Persist the column config
    sb.table('jobs').update({'hard_bound_fields': columns}).eq(
        'position_name', position_name
    ).execute()

    # ── Fetch new master sheet rows ──────────────────────────────────────────
    from .ingestion_views import _read_sheet_as_rows, _normalise_row

    new_master_rows = []
    new_master_len = master_prev_len  # default: no change if no sheet

    if master_url:
        try:
            _headers, all_master_rows = _read_sheet_as_rows(master_url)
            new_master_len = len(all_master_rows)
            new_master_rows = [_normalise_row(r) for r in all_master_rows[master_prev_len:]]
        except Exception as exc:
            # Non-fatal if we have CSV data; fatal if nothing else
            pass

    # ── Fetch CSV buffer rows ────────────────────────────────────────────────
    csv_resp = sb.table('csv_file_data').select('data').eq(
        'job_position_name', position_name
    ).execute()
    csv_rows = [row['data'] for row in (csv_resp.data or [])]

    all_new_rows = new_master_rows + csv_rows

    if not all_new_rows:
        return JsonResponse(
            {'message': 'No new candidates to process', 'num_candidates': 0},
            status=200,
        )

    # ── Insert into candidates table (assigns DB IDs) ────────────────────────
    records = [
        {'job_position_name': position_name, 'evaluated': False, 'data': row}
        for row in all_new_rows
    ]
    inserted = sb.table('candidates').insert(records).execute()
    inserted_candidates = inserted.data or []

    # ── Advance master cursor and clear CSV buffer ───────────────────────────
    sb.table('jobs').update({
        'master_previous_processed_length': new_master_len,
    }).eq('position_name', position_name).execute()

    sb.table('csv_file_data').delete().eq('job_position_name', position_name).execute()

    # ── Build payload for hard-bound analyzer ────────────────────────────────
    candidates_for_service = []
    for c in inserted_candidates:
        flat = dict(c.get('data', {}))
        flat['id'] = c['id']
        candidates_for_service.append(flat)

    payload = {
        'job_position': position_name,
        'columns': columns,
        'candidates': candidates_for_service,
    }

    create_notification(
        position_name,
        title='Hard-Bound Analysis Started',
        message=f'{len(candidates_for_service)} candidate(s) queued for hard-bound analysis.',
        notif_type='info',
    )

    analyzer_url = getattr(settings, 'HARD_BOUND_ANALYZER_URL', '').rstrip('/')
    t = threading.Thread(
        target=_send_to_hard_bound_analyzer,
        args=(f'{analyzer_url}/hard-bound', payload),
        daemon=True,
    )
    t.start()

    return JsonResponse(
        {
            'message': 'Hard-bound analysis started',
            'num_candidates': len(candidates_for_service),
        },
        status=202,
    )
