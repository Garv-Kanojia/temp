import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from core.supabase_client import get_client


def _parse_payload(request):
    try:
        return json.loads(request.body)
    except (json.JSONDecodeError, Exception):
        return None


def _clean_text(value):
    return str(value or '').strip()


@csrf_exempt
def prompt_list_create(request):
    sb = get_client()

    if request.method == 'GET':
        resp = sb.table('prompts').select('id, name, text').order('id').execute()
        return JsonResponse(resp.data or [], safe=False)

    if request.method == 'POST':
        data = _parse_payload(request)
        if data is None:
            return JsonResponse({'error': 'Invalid JSON body'}, status=400)

        name = _clean_text(data.get('name'))
        text = _clean_text(data.get('text'))

        if not name:
            return JsonResponse({'error': 'Prompt name is required'}, status=400)
        if not text:
            return JsonResponse({'error': 'Prompt text is required'}, status=400)

        resp = sb.table('prompts').insert({'name': name, 'text': text}).execute()
        if not resp.data:
            return JsonResponse({'error': 'Failed to create prompt'}, status=400)
        return JsonResponse(resp.data[0], status=201)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@csrf_exempt
def prompt_detail(request, prompt_id):
    sb = get_client()

    if request.method == 'PATCH':
        data = _parse_payload(request)
        if data is None:
            return JsonResponse({'error': 'Invalid JSON body'}, status=400)

        update_data = {}
        if 'name' in data:
            name = _clean_text(data.get('name'))
            if not name:
                return JsonResponse({'error': 'Prompt name is required'}, status=400)
            update_data['name'] = name
        if 'text' in data:
            text = _clean_text(data.get('text'))
            if not text:
                return JsonResponse({'error': 'Prompt text is required'}, status=400)
            update_data['text'] = text

        if not update_data:
            return JsonResponse({'error': 'No fields to update'}, status=400)

        resp = sb.table('prompts').update(update_data).eq('id', prompt_id).execute()
        if not resp.data:
            return JsonResponse({'error': 'Prompt not found'}, status=404)
        return JsonResponse(resp.data[0])

    if request.method == 'DELETE':
        resp = sb.table('prompts').delete().eq('id', prompt_id).execute()
        if not resp.data:
            return JsonResponse({'error': 'Prompt not found'}, status=404)
        return JsonResponse({'status': 'deleted'})

    return JsonResponse({'error': 'Method not allowed'}, status=405)