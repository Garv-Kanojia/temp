import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from core.supabase_client import get_client

ALLOWED_TYPES = {'info', 'success', 'warning', 'error'}


def _parse_payload(request):
    try:
        return json.loads(request.body)
    except (json.JSONDecodeError, Exception):
        return None


def _clean(value):
    return str(value or '').strip()


def create_notification(position_name, title, message='', notif_type='info'):
    """Internal helper: insert a notification row.  Returns the created row or None."""
    if notif_type not in ALLOWED_TYPES:
        notif_type = 'info'
    sb = get_client()
    resp = sb.table('notifications').insert({
        'job_position_name': position_name,
        'title': title,
        'message': message,
        'type': notif_type,
    }).execute()
    return resp.data[0] if resp.data else None


@csrf_exempt
def notification_list_create(request, position_name):
    sb = get_client()

    if request.method == 'GET':
        # Return only non-expired notifications, newest first
        resp = (
            sb.table('notifications')
            .select('id, title, message, type, is_read, created_at, expires_at')
            .eq('job_position_name', position_name)
            .gt('expires_at', 'now()')
            .order('created_at', desc=True)
            .execute()
        )
        return JsonResponse(resp.data or [], safe=False)

    if request.method == 'POST':
        data = _parse_payload(request)
        if data is None:
            return JsonResponse({'error': 'Invalid JSON body'}, status=400)

        title = _clean(data.get('title'))
        if not title:
            return JsonResponse({'error': 'title is required'}, status=400)

        message = _clean(data.get('message', ''))
        notif_type = _clean(data.get('type', 'info'))
        if notif_type not in ALLOWED_TYPES:
            return JsonResponse({'error': f'type must be one of {sorted(ALLOWED_TYPES)}'}, status=400)

        row = create_notification(position_name, title, message, notif_type)
        if row is None:
            return JsonResponse({'error': 'Failed to create notification'}, status=400)
        return JsonResponse(row, status=201)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@csrf_exempt
def notification_detail(request, position_name, notification_id):
    sb = get_client()

    # Scope every operation to the correct job to prevent cross-job access.
    if request.method == 'PATCH':
        data = _parse_payload(request)
        if data is None:
            return JsonResponse({'error': 'Invalid JSON body'}, status=400)

        update_data = {}
        if 'is_read' in data:
            update_data['is_read'] = bool(data['is_read'])

        if not update_data:
            return JsonResponse({'error': 'No updatable fields provided'}, status=400)

        resp = (
            sb.table('notifications')
            .update(update_data)
            .eq('id', notification_id)
            .eq('job_position_name', position_name)
            .execute()
        )
        if not resp.data:
            return JsonResponse({'error': 'Notification not found'}, status=404)
        return JsonResponse(resp.data[0])

    if request.method == 'DELETE':
        resp = (
            sb.table('notifications')
            .delete()
            .eq('id', notification_id)
            .eq('job_position_name', position_name)
            .execute()
        )
        if not resp.data:
            return JsonResponse({'error': 'Notification not found'}, status=404)
        return JsonResponse({'deleted': True})

    return JsonResponse({'error': 'Method not allowed'}, status=405)
