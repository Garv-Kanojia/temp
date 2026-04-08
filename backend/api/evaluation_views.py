import json
import logging
import re
import io
import os
import threading
import concurrent.futures
import requests as http_requests
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
from core.supabase_client import get_client
from .notification_views import create_notification

log = logging.getLogger('backend.evaluation')


DEFAULT_EVALUATION_FIELDS = [
    {'name': 'resume', 'weight': 35},
    {'name': 'github', 'weight': 20},
    {'name': 'college', 'weight': 10},
    {'name': 'gpa', 'weight': 15},
    {'name': 'best_project', 'weight': 10},
    {'name': 'research_work', 'weight': 10},
]


# ---------------------------------------------------------------------------
# Resume text extraction (Google Drive PDFs)
# ---------------------------------------------------------------------------

def _extract_drive_file_id(url: str):
    """Extract Google Drive file ID from various URL formats."""
    if not url:
        return None
    for pattern in [r'/file/d/([a-zA-Z0-9_-]+)', r'id=([a-zA-Z0-9_-]+)', r'/d/([a-zA-Z0-9_-]+)']:
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    return None


def _extract_resume_text(resume_value: str) -> str:
    """Return plain text from a resume field.

    If the value looks like a Google Drive URL the PDF is downloaded and
    parsed; otherwise the value is returned as-is (already plain text).
    """
    if not resume_value:
        return ''
    value = str(resume_value).strip()
    if not (value.startswith('http://') or value.startswith('https://')):
        return value  # already plain text

    file_id = _extract_drive_file_id(value)
    try:
        from PyPDF2 import PdfReader

        if file_id:
            download_url = f'https://drive.google.com/uc?id={file_id}&export=download'
            log.info('Downloading resume PDF from Drive file_id=%s', file_id)
            resp = http_requests.get(download_url, timeout=30, allow_redirects=True)
            if resp.status_code != 200:
                log.warning('Drive download failed: status=%d for file_id=%s', resp.status_code, file_id)
                return ''

            # Google Drive returns an HTML warning page for large files instead of the PDF.
            # Extract the confirm token and retry if that happens.
            content_type = resp.headers.get('Content-Type', '')
            if 'html' in content_type.lower():
                confirm_match = re.search(r'confirm=([0-9A-Za-z_\-]+)', resp.text)
                if confirm_match:
                    confirm_token = confirm_match.group(1)
                    download_url = f'https://drive.google.com/uc?id={file_id}&export=download&confirm={confirm_token}'
                    log.info('Retrying Drive download with confirm token for file_id=%s', file_id)
                    resp = http_requests.get(download_url, timeout=30, allow_redirects=True)
                    content_type = resp.headers.get('Content-Type', '')
                if 'html' in content_type.lower():
                    log.warning(
                        'Drive returned HTML instead of PDF for file_id=%s '
                        '— file is likely private or requires login. '
                        'Share the file publicly (Anyone with the link → Viewer).',
                        file_id,
                    )
                    return ''
        else:
            log.info('Downloading resume PDF from direct URL: %.120s', value)
            resp = http_requests.get(value, timeout=30, allow_redirects=True)
            if resp.status_code != 200:
                log.warning('Resume download failed: status=%d for URL=%.120s', resp.status_code, value)
                return ''
            content_type = resp.headers.get('Content-Type', '')
            if 'html' in content_type.lower():
                log.warning('Resume URL returned HTML instead of PDF: %.120s', value)
                return ''

        reader = PdfReader(io.BytesIO(resp.content))
        text = ''
        for page in reader.pages:
            page_text = page.extract_text()
            if page_text:
                text += page_text + '\n'
        extracted = text.strip()
        log.info('Extracted %d chars from resume PDF (file_id=%s)', len(extracted), file_id)
        return extracted
    except Exception as exc:
        log.error('Failed to extract resume text: %s', exc, exc_info=True)
        return ''


# ---------------------------------------------------------------------------
# Fire-and-forget helper
# ---------------------------------------------------------------------------

def _send_to_evaluator(url: str, payload: dict):
    """Send payload to the evaluator service; swallow all errors."""
    try:
        log.info('Sending %d candidates to evaluator at %s', len(payload.get('candidates', [])), url)
        resp = http_requests.post(url, json=payload, timeout=10)
        log.info('Evaluator responded: status=%d', resp.status_code)
    except Exception as exc:
        log.error('Failed to reach evaluator service: %s', exc)


def _flatten_candidate(candidate: dict) -> dict:
    """Return a flat candidate payload for the evaluator service."""
    flat = {}
    data = candidate.get('data', {})
    # Supabase may return JSONB as a JSON-encoded string — decode it
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (json.JSONDecodeError, ValueError):
            data = {}
    if isinstance(data, dict):
        flat.update(data)

    for key, value in candidate.items():
        if key != 'data':
            flat[key] = value

    return flat


def _find_column_by_keyword(flat: dict, keyword: str) -> str | None:
    """Return the first key in flat whose name contains keyword (case-insensitive)."""
    kw = keyword.lower()
    for k in flat:
        if kw in str(k).lower():
            return k
    return None


def _find_resume_source(flat: dict) -> tuple[str | None, str]:
    """Return the most likely source column and value for a candidate resume.

    Prefers URL-bearing fields like resume/cv/link columns and ignores the derived
    resume_text field so we do not re-select an empty extracted value.
    """
    excluded_keys = {'resume_text', 'github_link', 'data'}

    def _is_plausible_value(value: str) -> bool:
        return bool(value and len(value) >= 10)

    def _priority_for_key(key: str) -> int | None:
        lower = key.lower()
        if lower in excluded_keys:
            return None
        if 'resume' in lower:
            return 0
        if 'cv' in lower:
            return 1
        if 'curriculum' in lower:
            return 2
        if 'pdf' in lower:
            return 3
        if 'attachment' in lower or 'file' in lower:
            return 4
        if 'document' in lower or 'link' in lower or 'url' in lower:
            return 5
        return None

    ranked_candidates: list[tuple[int, str, str]] = []
    url_like_fallback: tuple[str, str] | None = None

    for key, value in flat.items():
        if not isinstance(value, str):
            continue

        raw_value = value.strip()
        if not _is_plausible_value(raw_value):
            continue

        if url_like_fallback is None and raw_value.startswith(('http://', 'https://')):
            if str(key).lower() not in excluded_keys:
                url_like_fallback = (str(key), raw_value)

        priority = _priority_for_key(str(key))
        if priority is None:
            continue

        ranked_candidates.append((priority, str(key), raw_value))

    if ranked_candidates:
        ranked_candidates.sort(key=lambda item: (item[0], item[1].lower()))
        return ranked_candidates[0][1], ranked_candidates[0][2]

    if url_like_fallback is not None:
        return url_like_fallback

    return None, ''


def _resolve_prompt_name(sb, prompt_name):
    """Load and validate a prompt by name.  Returns the prompt row or None if no name given.

    Raises ValueError with a user-facing message when the name is given but invalid.
    """
    name = str(prompt_name or '').strip()
    if not name:
        return None

    resp = sb.table('prompts').select('id, name, text').eq('name', name).execute()
    rows = resp.data or []
    if not rows:
        raise ValueError(f'Prompt "{name}" was not found. Create it in the Prompts tab first.')

    prompt = rows[0]
    if not str(prompt.get('text', '')).strip():
        raise ValueError(f'Prompt "{name}" has no text.')

    return prompt


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@csrf_exempt
def evaluation_config(request, position_name):
    """GET/PATCH evaluation fields configuration stored on the job.

    GET  → { evaluation_fields: [{name, weight}, ...], available_fields: [...] }
    PATCH → body { fields: [{name, weight}, ...] } → saves to evaluation_fields
    """
    sb = get_client()

    if request.method == 'GET':
        job_resp = sb.table('jobs').select(
            'evaluation_fields, available_fields, evaluation_last_round'
        ).eq('position_name', position_name).execute()
        if not job_resp.data:
            return JsonResponse({'error': 'Job not found'}, status=404)
        job = job_resp.data[0]

        eval_fields_raw = job.get('evaluation_fields') or []
        # Support both list-of-objects and legacy dict formats
        if isinstance(eval_fields_raw, dict):
            eval_fields = [{'name': k, 'weight': v} for k, v in eval_fields_raw.items()]
        elif isinstance(eval_fields_raw, list):
            eval_fields = eval_fields_raw
        else:
            eval_fields = []

        if not eval_fields:
            eval_fields = []

        available_raw = job.get('available_fields') or {}
        if isinstance(available_raw, dict):
            available = available_raw.get('fields', [])
        elif isinstance(available_raw, list):
            available = available_raw
        else:
            available = []

        all_available = list(dict.fromkeys(available))

        # Count processed candidates that have NOT yet been evaluated
        processed_resp = (
            sb.table('processed')
            .select('candidate_id')
            .eq('position_name', position_name)
            .execute()
        )
        all_processed_ids = {row['candidate_id'] for row in (processed_resp.data or [])}

        evaluated_resp = (
            sb.table('evaluation_results')
            .select('candidate_id')
            .eq('job_position_name', position_name)
            .execute()
        )
        evaluated_ids = {row['candidate_id'] for row in (evaluated_resp.data or [])}

        processed_count = len(all_processed_ids - evaluated_ids)

        return JsonResponse({
            'evaluation_fields': eval_fields,
            'available_fields': all_available,
            'evaluation_last_round': job.get('evaluation_last_round'),
            'processed_count': processed_count,
        })

    if request.method == 'PATCH':
        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, Exception):
            return JsonResponse({'error': 'Invalid JSON body'}, status=400)

        fields = body.get('fields')
        if not isinstance(fields, list):
            return JsonResponse({'error': '"fields" must be a list'}, status=400)

        resp = sb.table('jobs').update({'evaluation_fields': fields}).eq(
            'position_name', position_name
        ).execute()
        if not resp.data:
            return JsonResponse({'error': 'Job not found'}, status=404)
        return JsonResponse({'evaluation_fields': fields})

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@csrf_exempt
def trigger_evaluation(request, position_name):
    """Fetch all candidates from the processed table, download their resumes,
    then fire-and-forget the formatted payload to the candidate-evaluator service.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    sb = get_client()

    try:
        body = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, Exception):
        return JsonResponse({'error': 'Invalid JSON body'}, status=400)

    # Load job details + evaluation fields
    job_resp = sb.table('jobs').select(
        'jd_text, evaluation_fields'
    ).eq('position_name', position_name).execute()
    if not job_resp.data:
        return JsonResponse({'error': 'Job not found'}, status=404)

    job = job_resp.data[0]
    jd = str(job.get('jd_text', '')).strip()
    if not jd:
        return JsonResponse({'error': 'Job description is required'}, status=400)

    # Build scoring_parameters from evaluation_fields
    eval_fields_raw = job.get('evaluation_fields') or []
    if isinstance(eval_fields_raw, dict):
        scoring_parameters = {k: float(v) for k, v in eval_fields_raw.items()}
    elif isinstance(eval_fields_raw, list) and eval_fields_raw:
        scoring_parameters = {f['name']: float(f['weight']) for f in eval_fields_raw if 'name' in f and 'weight' in f}
    else:
        scoring_parameters = {f['name']: float(f['weight']) for f in DEFAULT_EVALUATION_FIELDS}

    if not scoring_parameters:
        scoring_parameters = {f['name']: float(f['weight']) for f in DEFAULT_EVALUATION_FIELDS}

    prompt_name = str(body.get('prompt_name') or '').strip() or None
    if prompt_name:
        try:
            _resolve_prompt_name(sb, prompt_name)
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=400)

    log.info("trigger_evaluation: job='%s', scoring_parameters=%s, prompt='%s'", position_name, scoring_parameters, prompt_name)

    # Fetch candidates from the processed table (hard-bound passed)
    processed_resp = (
        sb.table('processed')
        .select('candidate_id')
        .eq('position_name', position_name)
        .execute()
    )
    all_processed_ids = [row['candidate_id'] for row in (processed_resp.data or [])]
    log.info("Processed candidates found: %d", len(all_processed_ids))

    if not all_processed_ids:
        return JsonResponse({'error': 'No processed candidates found. Run Hard-Bound Analysis first.'}, status=400)

    # Exclude candidates that have already been evaluated
    evaluated_resp = (
        sb.table('evaluation_results')
        .select('candidate_id')
        .eq('job_position_name', position_name)
        .execute()
    )
    evaluated_ids = {row['candidate_id'] for row in (evaluated_resp.data or [])}
    processed_ids = [cid for cid in all_processed_ids if cid not in evaluated_ids]
    log.info("Unevaluated candidates to process: %d (skipped %d already evaluated)", len(processed_ids), len(evaluated_ids))

    if not processed_ids:
        return JsonResponse({'error': 'All processed candidates have already been evaluated. Add new candidates and run Hard-Bound Analysis first.'}, status=400)

    # Fetch full candidate data for each processed id
    candidates_resp = (
        sb.table('candidates')
        .select('id, data')
        .in_('id', processed_ids)
        .execute()
    )
    raw_candidates = candidates_resp.data or []

    if not raw_candidates:
        return JsonResponse({'error': 'No candidate data found for processed candidates'}, status=400)

    # Flatten candidates first (CPU-bound / no I/O)
    flattened = [_flatten_candidate(cand) for cand in raw_candidates]

    def _download_resume(flat: dict) -> dict:
        if 'resume_text' not in flat or not flat['resume_text']:
            resume_col, resume_raw = _find_resume_source(flat)
            log.info("Candidate id=%s: resume source detected as '%s'", flat.get('id'), resume_col)
            if not resume_raw and resume_col:
                resume_raw = str(flat.get(resume_col, ''))
            flat['resume_text'] = _extract_resume_text(resume_raw)
            log.info(
                "Candidate id=%s: resume_text extracted (%d chars)",
                flat.get('id'), len(flat['resume_text']),
            )
        else:
            log.info("Candidate id=%s: resume_text already present (%d chars)", flat.get('id'), len(flat['resume_text']))

        # Extract github_link from the column whose name contains "github"
        if 'github_link' not in flat or not flat['github_link']:
            github_col = _find_column_by_keyword(flat, 'github')
            if github_col:
                flat['github_link'] = str(flat.get(github_col, '')).strip()
                log.info("Candidate id=%s: github_link detected from column '%s': %s", flat.get('id'), github_col, flat['github_link'])
            else:
                flat['github_link'] = ''
        return flat

    # Download all resumes in parallel (I/O-bound: HTTP + PDF parse)
    max_workers = max(1, min(len(flattened), (os.cpu_count() or 1) * 8))
    log.info('Downloading resumes with %d worker(s)', max_workers)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        candidates_for_service = list(executor.map(_download_resume, flattened))

    github_analysis = any(
        str(c.get('github_link', '')).strip()
        for c in candidates_for_service
    )
    log.info("github_analysis flag: %s", github_analysis)

    payload = {
        'job_position': position_name,
        'jd': jd,
        'num_candidates': len(candidates_for_service),
        'github_analysis': github_analysis,
        'candidates': candidates_for_service,
        'scoring_parameters': scoring_parameters,
        'evaluation_prompt_name': prompt_name,
    }

    create_notification(
        position_name,
        title='Evaluation Started',
        message=f'{len(candidates_for_service)} candidate(s) queued for evaluation.',
        notif_type='info',
    )

    evaluator_url = settings.CANDIDATE_EVALUATOR_URL.rstrip('/')
    t = threading.Thread(
        target=_send_to_evaluator,
        args=(f'{evaluator_url}/analyze', payload),
        daemon=True,
    )
    t.start()

    return JsonResponse(
        {'message': 'Evaluation started', 'num_candidates': len(candidates_for_service)},
        status=202,
    )


@csrf_exempt
def get_results(request, position_name):
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    sb = get_client()
    resp = (
        sb.table('evaluation_results')
        .select('*, candidates(data)')
        .eq('job_position_name', position_name)
        .order('id', desc=True)
        .execute()
    )
    return JsonResponse(resp.data, safe=False)


@csrf_exempt
def update_result_verdict(request, position_name, result_id):
    """PATCH verdict on a single evaluation result (e.g. borderline → accepted).

    Body: { "verdict": "accepted" }
    Also updates the corresponding counter columns on the jobs row.
    """
    if request.method != 'PATCH':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    sb = get_client()

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, Exception):
        return JsonResponse({'error': 'Invalid JSON body'}, status=400)

    new_verdict = body.get('verdict')
    allowed_verdicts = ('accepted', 'rejected', 'borderline', 'hard-bound')
    if new_verdict not in allowed_verdicts:
        return JsonResponse({'error': f'verdict must be one of {allowed_verdicts}'}, status=400)

    # Fetch current result to get old verdict
    result_resp = (
        sb.table('evaluation_results')
        .select('id, verdict')
        .eq('id', result_id)
        .eq('job_position_name', position_name)
        .execute()
    )
    if not result_resp.data:
        return JsonResponse({'error': 'Result not found'}, status=404)

    old_verdict = result_resp.data[0]['verdict']
    if old_verdict == new_verdict:
        return JsonResponse({'id': result_id, 'verdict': new_verdict})

    # Update the verdict
    sb.table('evaluation_results').update({'verdict': new_verdict}).eq('id', result_id).execute()

    # Adjust job counter columns
    counter_map = {
        'accepted': 'accepted',
        'rejected': 'rejected',
        'borderline': 'borderline',
        # 'hard-bound' results are stored but the jobs table has no "hard_bound" counter column
    }
    job_resp = (
        sb.table('jobs')
        .select('accepted, borderline, rejected')
        .eq('position_name', position_name)
        .execute()
    )
    if job_resp.data:
        job = job_resp.data[0]
        updates = {}
        if old_verdict in counter_map:
            col = counter_map[old_verdict]
            updates[col] = max(0, (job.get(col) or 0) - 1)
        if new_verdict in counter_map:
            col = counter_map[new_verdict]
            updates[col] = updates.get(col, job.get(col) or 0) + 1
        if updates:
            sb.table('jobs').update(updates).eq('position_name', position_name).execute()

    return JsonResponse({'id': result_id, 'verdict': new_verdict})
