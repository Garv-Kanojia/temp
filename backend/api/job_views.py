import json
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from core.supabase_client import get_client


@csrf_exempt
def job_list_create(request):
    sb = get_client()

    if request.method == 'GET':
        resp = sb.table('jobs').select('*').execute()
        jobs = resp.data or []
        return JsonResponse(jobs, safe=False)

    if request.method == 'POST':
        data = json.loads(request.body)
        position_name = data.get('position_name', '').strip()
        if not position_name:
            return JsonResponse({'error': 'Position name is required'}, status=400)
        if '/' in position_name:
            return JsonResponse({'error': 'Position name must not contain "/"'}, status=400)

        existing = sb.table('jobs').select('position_name').eq(
            'position_name', position_name
        ).execute()
        if existing.data:
            return JsonResponse({'error': 'A job with this position name already exists'}, status=400)

        job_data = {
            'position_name': position_name,
            'jd_text': data.get('jd_text', ''),
            'work_mode': data.get('work_mode', 'hybrid'),
            'employment_type': data.get('employment_type', 'full-time'),
            'vacancy': data.get('vacancy', 1),
        }
        resp = sb.table('jobs').insert(job_data).execute()
        return JsonResponse(resp.data[0], status=201)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@csrf_exempt
def job_detail(request, position_name):
    sb = get_client()

    if request.method == 'GET':
        resp = sb.table('jobs').select('*').eq('position_name', position_name).execute()
        if not resp.data:
            return JsonResponse({'error': 'Job not found'}, status=404)
        job = resp.data[0]
        # Include pending CSV row count from buffer table
        csv_resp = sb.table('csv_file_data').select('id').eq('job_position_name', position_name).execute()
        job['csv_pending_count'] = len(csv_resp.data or [])
        return JsonResponse(job)

    if request.method == 'PATCH':
        data = json.loads(request.body)
        update_data = {}
        for field in ('jd_text', 'work_mode', 'employment_type', 'vacancy'):
            if field in data:
                update_data[field] = data[field]
        if not update_data:
            return JsonResponse({'error': 'No fields to update'}, status=400)

        resp = sb.table('jobs').update(update_data).eq('position_name', position_name).execute()
        if not resp.data:
            return JsonResponse({'error': 'Job not found'}, status=404)
        return JsonResponse(resp.data[0])

    if request.method == 'DELETE':
        sb.table('jobs').delete().eq('position_name', position_name).execute()
        return JsonResponse({'status': 'deleted'})

    return JsonResponse({'error': 'Method not allowed'}, status=405)
