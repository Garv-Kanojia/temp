import json
import logging
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from core.supabase_client import get_client

log = logging.getLogger('backend.email')

ALLOWED_VERDICTS = {'accepted', 'rejected', 'borderline', 'hard-bound'}

# Common SMTP presets (host, port, use_tls)
SMTP_PRESETS = {
    'gmail': ('smtp.gmail.com', 587, True),
    'outlook': ('smtp.office365.com', 587, True),
    'yahoo': ('smtp.mail.yahoo.com', 587, True),
}


def _find_by_keyword(data: dict, keyword: str) -> tuple[str | None, str | None]:
    """Return (key, value) of the matching column using shortest-key-wins strategy.

    All column names are lowercased before checking for `keyword` substring.
    Among all matching keys, the one with the shortest name is preferred so that
    a column like ``name`` or ``email`` beats ``best_ai_project_name`` or
    ``email_verified``.
    """
    if not isinstance(data, dict):
        return None, None
    kw = keyword.lower()
    candidates = [
        (str(k), str(v or '').strip())
        for k, v in data.items()
        if kw in str(k).lower() and str(v or '').strip()
    ]
    if not candidates:
        return None, None
    # Sort by ascending key length, then alphabetically for stable ordering
    candidates.sort(key=lambda t: (len(t[0]), t[0].lower()))
    return candidates[0]


def _find_email_in_data(data: dict) -> str:
    """Return the email address from candidate data.

    Looks for columns whose name contains 'mail' (covers 'email', 'e-mail',
    'mail', 'mail_id', etc.).  Picks the column with the shortest key name.
    Only returns a value that contains '@'.
    """
    if not isinstance(data, dict):
        return ''
    _, val = _find_by_keyword(data, 'mail')
    if val and '@' in val:
        return val
    return ''


def _find_name_in_data(data: dict) -> str:
    """Return the candidate's name from candidate data.

    Looks for columns whose name contains 'name' and picks the shortest key,
    so ``name`` / ``full_name`` wins over ``best_ai_project_name``.
    """
    if not isinstance(data, dict):
        return 'Candidate'
    _, val = _find_by_keyword(data, 'name')
    return val if val else 'Candidate'


def _render_template(template: str, name: str, email: str) -> str:
    """Replace {name} and {email} placeholders in the template."""
    return template.replace('{name}', name).replace('{email}', email)


@csrf_exempt
def email_candidates(request, position_name):
    """
    GET  → preview: returns list of unmailed candidates grouped by verdict.
           Query param: ?verdict=accepted|rejected|borderline|hard-bound  (optional)

    POST → send emails to all unmailed candidates with the given verdict.
           Body: {
               sender_email: str,
               sender_password: str,
               smtp_preset: str (optional, default "gmail"),
               smtp_host: str (optional, overrides preset),
               smtp_port: int (optional, overrides preset),
               subject: str,
               body: str,          # plain-text; supports {name} and {email} placeholders
               verdict: str,       # accepted | rejected | borderline | hard-bound
           }
           Response: { sent: int, failed: int, errors: [str], total: int }
    """
    sb = get_client()

    if request.method == 'GET':
        verdict_filter = request.GET.get('verdict', '').strip()
        query = (
            sb.table('evaluation_results')
            .select('id, verdict, mailed, candidates(data)')
            .eq('job_position_name', position_name)
            .eq('mailed', False)
        )
        if verdict_filter and verdict_filter in ALLOWED_VERDICTS:
            query = query.eq('verdict', verdict_filter)
        resp = query.order('verdict').execute()
        rows = resp.data or []

        preview = []
        for row in rows:
            candidate_data = row.get('candidates', {}) or {}
            if isinstance(candidate_data, dict):
                data = candidate_data.get('data') or {}
            else:
                data = {}
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except (json.JSONDecodeError, ValueError):
                    data = {}
            email_addr = _find_email_in_data(data)
            name = _find_name_in_data(data)
            preview.append({
                'id': row['id'],
                'verdict': row['verdict'],
                'name': name,
                'email': email_addr,
                'has_email': bool(email_addr),
            })

        counts = {}
        for item in preview:
            v = item['verdict']
            counts[v] = counts.get(v, 0) + 1

        return JsonResponse({
            'candidates': preview,
            'counts': counts,
            'total': len(preview),
        })

    if request.method == 'POST':
        try:
            body = json.loads(request.body)
        except (json.JSONDecodeError, Exception):
            return JsonResponse({'error': 'Invalid JSON body'}, status=400)

        # --- Validate inputs ---
        sender_email = str(body.get('sender_email') or '').strip()
        sender_password = str(body.get('sender_password') or '').strip()
        subject = str(body.get('subject') or '').strip()
        email_body = str(body.get('body') or '').strip()
        verdict = str(body.get('verdict') or '').strip()

        if not sender_email or '@' not in sender_email:
            return JsonResponse({'error': 'sender_email is required and must be a valid address'}, status=400)
        if not sender_password:
            return JsonResponse({'error': 'sender_password is required'}, status=400)
        if not subject:
            return JsonResponse({'error': 'subject is required'}, status=400)
        if not email_body:
            return JsonResponse({'error': 'body is required'}, status=400)
        if verdict not in ALLOWED_VERDICTS:
            return JsonResponse({'error': f'verdict must be one of {sorted(ALLOWED_VERDICTS)}'}, status=400)

        # --- SMTP settings ---
        preset_key = str(body.get('smtp_preset') or 'gmail').strip().lower()
        preset = SMTP_PRESETS.get(preset_key, SMTP_PRESETS['gmail'])
        smtp_host = str(body.get('smtp_host') or preset[0]).strip()
        try:
            smtp_port = int(body.get('smtp_port') or preset[1])
        except (TypeError, ValueError):
            smtp_port = preset[1]

        # --- Fetch unmailed candidates for this verdict ---
        resp = (
            sb.table('evaluation_results')
            .select('id, verdict, mailed, candidates(data)')
            .eq('job_position_name', position_name)
            .eq('verdict', verdict)
            .eq('mailed', False)
            .execute()
        )
        rows = resp.data or []
        if not rows:
            return JsonResponse({'sent': 0, 'failed': 0, 'errors': [], 'total': 0,
                                  'message': 'No unmailed candidates found for this verdict.'})

        # --- Build recipient list ---
        recipients = []
        for row in rows:
            candidate_data = row.get('candidates', {}) or {}
            if isinstance(candidate_data, dict):
                data = candidate_data.get('data') or {}
            else:
                data = {}
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except (json.JSONDecodeError, ValueError):
                    data = {}
            email_addr = _find_email_in_data(data)
            name = _find_name_in_data(data)
            if email_addr:
                recipients.append({'result_id': row['id'], 'email': email_addr, 'name': name})
            else:
                log.warning('No email found for evaluation_result id=%s (job=%s)', row['id'], position_name)

        if not recipients:
            return JsonResponse({'sent': 0, 'failed': 0, 'errors': ['No candidates with email addresses found.'],
                                  'total': len(rows)})

        # --- Connect to SMTP and send ---
        sent_ids = []
        failed_errors = []

        try:
            context = ssl.create_default_context()
            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(sender_email, sender_password)

                for recipient in recipients:
                    personalised_body = _render_template(email_body, recipient['name'], recipient['email'])
                    personalised_subject = _render_template(subject, recipient['name'], recipient['email'])

                    msg = MIMEMultipart('alternative')
                    msg['Subject'] = personalised_subject
                    msg['From'] = sender_email
                    msg['To'] = recipient['email']
                    msg.attach(MIMEText(personalised_body, 'plain'))

                    try:
                        server.sendmail(sender_email, recipient['email'], msg.as_string())
                        sent_ids.append(recipient['result_id'])
                        log.info('Email sent to %s (result_id=%s)', recipient['email'], recipient['result_id'])
                    except smtplib.SMTPException as exc:
                        err_msg = f"Failed to send to {recipient['email']}: {exc}"
                        log.warning(err_msg)
                        failed_errors.append(err_msg)

        except smtplib.SMTPAuthenticationError:
            return JsonResponse({'error': 'SMTP authentication failed. Check your email and password (use an App Password for Gmail).'}, status=400)
        except smtplib.SMTPConnectError as exc:
            return JsonResponse({'error': f'Could not connect to SMTP server {smtp_host}:{smtp_port}: {exc}'}, status=400)
        except Exception as exc:
            log.error('SMTP error: %s', exc, exc_info=True)
            return JsonResponse({'error': f'SMTP error: {exc}'}, status=500)

        # --- Mark sent candidates as mailed ---
        if sent_ids:
            for result_id in sent_ids:
                try:
                    sb.table('evaluation_results').update({'mailed': True}).eq('id', result_id).execute()
                except Exception as exc:
                    log.error('Failed to mark result_id=%s as mailed: %s', result_id, exc)

        return JsonResponse({
            'sent': len(sent_ids),
            'failed': len(failed_errors),
            'errors': failed_errors,
            'total': len(recipients),
        })

    return JsonResponse({'error': 'Method not allowed'}, status=405)
