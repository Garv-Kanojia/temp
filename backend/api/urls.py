from django.urls import path
from . import job_views, ingestion_views, evaluation_views, hard_bound_views, prompt_views, notification_views, email_views

urlpatterns = [
    path('jobs/', job_views.job_list_create, name='job-list-create'),
    path('jobs/<str:position_name>/', job_views.job_detail, name='job-detail'),
    path('jobs/<str:position_name>/master-sheet/', ingestion_views.set_master_sheet, name='set-master-sheet'),
    path('jobs/<str:position_name>/append-data/', ingestion_views.append_data, name='append-data'),
    path('jobs/<str:position_name>/candidates/', ingestion_views.list_candidates, name='list-candidates'),
    path('jobs/<str:position_name>/evaluation/config/', evaluation_views.evaluation_config, name='evaluation-config'),
    path('jobs/<str:position_name>/evaluate/', evaluation_views.trigger_evaluation, name='trigger-evaluation'),
    path('jobs/<str:position_name>/results/', evaluation_views.get_results, name='get-results'),
    path('jobs/<str:position_name>/results/<int:result_id>/', evaluation_views.update_result_verdict, name='update-result-verdict'),
    path('jobs/<str:position_name>/hard-bound/config/', hard_bound_views.hard_bound_config, name='hard-bound-config'),
    path('jobs/<str:position_name>/hard-bound/columns/', hard_bound_views.get_columns, name='hard-bound-columns'),
    path('jobs/<str:position_name>/hard-bound/trigger/', hard_bound_views.trigger_hard_bound, name='hard-bound-trigger'),
    path('prompts/', prompt_views.prompt_list_create, name='prompt-list-create'),
    path('prompts/<int:prompt_id>/', prompt_views.prompt_detail, name='prompt-detail'),
    path('jobs/<str:position_name>/notifications/', notification_views.notification_list_create, name='notification-list-create'),
    path('jobs/<str:position_name>/notifications/<int:notification_id>/', notification_views.notification_detail, name='notification-detail'),
    path('jobs/<str:position_name>/email-candidates/', email_views.email_candidates, name='email-candidates'),
]
