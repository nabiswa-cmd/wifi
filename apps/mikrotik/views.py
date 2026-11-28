import hashlib
import hmac
import io
import json
import logging
import math
import time
import zipfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.core.exceptions import ValidationError
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from urllib.parse import urlsplit

from apps.accounts.models import Role
from apps.tenants.context import tenant_context
from apps.tenants.roles import staff_role_name

from .configuration import (
    generate_hotspot_login_page, generate_setup_script, prepare_radius_identity,
)
from .forms import MikroTikRouterForm, MikroTikSetupForm
from .models import MikroTikJob, MikroTikRouter, MikroTikSetup

logger = logging.getLogger(__name__)

def _can_manage_routers(request):
    allowed_roles = (Role.RoleName.ADMIN, Role.RoleName.SUPER_ADMIN)
    return staff_role_name(request.user, request.tenant) in allowed_roles


def _router_setup_context(router=None, token=None, script=''):
    setup = None
    agent_status = None
    if router:
        try:
            setup = router.setup
        except MikroTikSetup.DoesNotExist:
            setup = None
        from .services import get_mikrotik_service
        agent_status = get_mikrotik_service(router).test_connection()
    return {
        'routers': MikroTikRouter.objects.order_by('name'),
        'router': router,
        'setup': setup,
        'agent_status': agent_status,
        'router_form': MikroTikRouterForm(
            instance=router,
            access_backend=setup.access_backend if setup else MikroTikSetup.AccessBackend.RADIUS,
        ),
        'setup_form': MikroTikSetupForm(instance=setup),
        'agent_token': token,
        'setup_script': script,
    }


@login_required(login_url='core:admin_login')
@never_cache
@require_http_methods(['GET', 'POST'])
def router_setup(request):
    if not _can_manage_routers(request):
        return HttpResponseForbidden('You do not have permission to manage routers for this business.')

    router_id = request.POST.get('router_id') if request.method == 'POST' else request.GET.get('router')
    router = get_object_or_404(MikroTikRouter.objects, pk=router_id) if router_id else None
    try:
        setup = router.setup if router else None
    except MikroTikSetup.DoesNotExist:
        setup = None

    token = None
    script = ''
    if request.method == 'POST':
        router_form = MikroTikRouterForm(
            request.POST,
            instance=router,
            access_backend=request.POST.get(
                'access_backend',
                setup.access_backend if setup else MikroTikSetup.AccessBackend.RADIUS,
            ),
        )
        setup_form = MikroTikSetupForm(request.POST, instance=setup)
        router_form_valid = router_form.is_valid()
        setup_form_valid = setup_form.is_valid()
        if router_form_valid and setup_form_valid:
            try:
                with transaction.atomic():
                    is_new = router is None
                    router = router_form.save(commit=False)
                    if is_new:
                        router.tenant = request.tenant
                    router.save()
                    setup = setup_form.save(commit=False)
                    setup.router = router
                    setup.save()
                    if setup.access_backend == MikroTikSetup.AccessBackend.RADIUS:
                        router = prepare_radius_identity(router, setup.routeros_version)
                    elif is_new:
                        token = router.issue_agent_token()
                        router.save(update_fields=['agent_token_hash', 'updated_at'])
                    portal_url = request.build_absolute_uri(reverse('customers:landing'))
                    portal_host = urlsplit(portal_url).hostname or ''
                    script = generate_setup_script(router, setup, portal_host=portal_host)
            except ValidationError as exc:
                setup_form.add_error('access_backend', exc)
            else:
                return render(request, 'mikrotik/router_setup.html', {
                    **_router_setup_context(router, token, script),
                    'saved': True,
                })
    else:
        router_form = MikroTikRouterForm(
            instance=router,
            access_backend=setup.access_backend if setup else MikroTikSetup.AccessBackend.RADIUS,
        )
        setup_form = MikroTikSetupForm(instance=setup)

    return render(request, 'mikrotik/router_setup.html', {
        **_router_setup_context(router),
        'router_form': router_form,
        'setup_form': setup_form,
    })


@login_required(login_url='core:admin_login')
@never_cache
@require_GET
def download_router_agent(request):
    if not _can_manage_routers(request):
        return HttpResponseForbidden('You do not have permission to manage routers for this business.')

    agent_dir = Path(__file__).resolve().parents[2] / 'agent'
    package_files = (
        'agent.py',
        'requirements.txt',
        '.env.example',
        'README.md',
        'nabiswa-agent.service',
    )
    package = io.BytesIO()
    with zipfile.ZipFile(package, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
        for filename in package_files:
            archive.write(agent_dir / filename, arcname=f'agent/{filename}')

    response = HttpResponse(package.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = 'attachment; filename="logic-isp-mikrotik-agent.zip"'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required(login_url='core:admin_login')
@never_cache
@require_GET
def download_router_hotspot_login(request, router_id):
    if not _can_manage_routers(request):
        return HttpResponseForbidden('You do not have permission to manage routers for this business.')

    router = get_object_or_404(MikroTikRouter.objects, pk=router_id)
    try:
        setup = router.setup
    except MikroTikSetup.DoesNotExist:
        return HttpResponse('This router has no saved setup.', status=404)
    if (
        setup.access_backend != MikroTikSetup.AccessBackend.RADIUS
        or setup.service_mode not in (MikroTikSetup.ServiceMode.HOTSPOT, MikroTikSetup.ServiceMode.BOTH)
    ):
        return HttpResponse('A RADIUS Hotspot setup is required for this portal file.', status=404)

    portal_url = request.build_absolute_uri(reverse('customers:landing'))
    response = HttpResponse(
        generate_hotspot_login_page(portal_url),
        content_type='text/html; charset=utf-8',
    )
    response['Content-Disposition'] = 'attachment; filename="login.html"'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required(login_url='core:admin_login')
@never_cache
@require_POST
def rotate_router_agent_token(request, router_id):
    if not _can_manage_routers(request):
        return HttpResponseForbidden('You do not have permission to manage routers for this business.')
    router = get_object_or_404(MikroTikRouter.objects, pk=router_id)
    token = router.issue_agent_token()
    router.save(update_fields=['agent_token_hash', 'updated_at'])
    return render(request, 'mikrotik/router_setup.html', {
        **_router_setup_context(router, token),
        'saved': True,
    })


def _authenticated_router(request):
    token = request.headers.get('Authorization', '').removeprefix('Bearer ').strip()
    if not token or not getattr(request, 'tenant', None):
        return None

    router_id = request.headers.get('X-MikroTik-Router-ID', '')
    if router_id:
        if not router_id.isdecimal():
            return None
        router = MikroTikRouter.objects.filter(
            pk=int(router_id), is_active=True, tenant=request.tenant,
        ).first()
        if not router or not router.agent_token_hash:
            return None
        token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
        return router if hmac.compare_digest(token_hash, router.agent_token_hash) else None

    # Keep the old credential working only for a single-tenant, single-router
    # installation. It must not become a shared credential across tenants.
    legacy_key = getattr(settings, 'MIKROTIK_AGENT_API_KEY', '')
    if not legacy_key or not hmac.compare_digest(token, legacy_key):
        return None
    from apps.tenants.models import Tenant
    if Tenant.objects.exclude(status=Tenant.Status.CLOSED).count() != 1:
        return None
    routers = list(MikroTikRouter.objects.filter(is_active=True)[:2])
    return routers[0] if len(routers) == 1 else None


@require_GET
def pending_jobs(request):
    router = _authenticated_router(request)
    if router is None:
        return JsonResponse({'detail': 'Unauthorized'}, status=401)

    try:
        requested_wait = float(request.GET.get('wait', 8))
    except (TypeError, ValueError):
        return JsonResponse({'detail': 'wait must be a number'}, status=400)
    if not math.isfinite(requested_wait):
        return JsonResponse({'detail': 'wait must be a finite number'}, status=400)
    wait_seconds = min(max(requested_wait, 0), 10)
    deadline = time.monotonic() + wait_seconds
    jobs = []
    while True:
        jobs = list(
            MikroTikJob.objects.filter(
                router=router, status=MikroTikJob.Status.PENDING,
            ).order_by('created_at')
        )
        if jobs or time.monotonic() >= deadline:
            break
        time.sleep(0.5)

    return JsonResponse({
        'jobs': [{'id': job.id, 'job_type': job.job_type, 'payload': job.payload} for job in jobs]
    })


@csrf_exempt
@require_POST
def complete_job(request, job_id):
    router = _authenticated_router(request)
    if router is None:
        return JsonResponse({'detail': 'Unauthorized'}, status=401)
    try:
        body = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'detail': 'Invalid JSON'}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({'detail': 'Request body must be an object'}, status=400)

    status = body.get('status')
    if status not in (MikroTikJob.Status.DONE, MikroTikJob.Status.FAILED):
        return JsonResponse({'detail': 'status must be DONE or FAILED'}, status=400)
    result_detail = body.get('detail', '')
    if not isinstance(result_detail, str):
        return JsonResponse({'detail': 'detail must be a string'}, status=400)

    try:
        job = MikroTikJob.objects.get(id=job_id, router=router)
    except MikroTikJob.DoesNotExist:
        return JsonResponse({'detail': 'Job not found'}, status=404)
    job.status = status
    job.result_detail = result_detail[:4000]
    job.completed_at = timezone.now()
    job.save(update_fields=['status', 'result_detail', 'completed_at'])
    return JsonResponse({'ok': True})


@csrf_exempt
@require_POST
def heartbeat(request):
    router = _authenticated_router(request)
    if router is None:
        return JsonResponse({'detail': 'Unauthorized'}, status=401)
    try:
        body = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'detail': 'Invalid JSON'}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({'detail': 'Request body must be an object'}, status=400)

    router.last_checked_at = timezone.now()
    router.last_connection_status = MikroTikRouter.ConnectionStatus.CONNECTED
    update_fields = ['last_checked_at', 'last_connection_status']
    if 'active_users' in body:
        router.cached_active_users = body['active_users']
        update_fields.append('cached_active_users')
    if 'active_sessions' in body:
        router.cached_active_sessions = body['active_sessions']
        update_fields.append('cached_active_sessions')
    router.save(update_fields=update_fields)

    samples = []
    if isinstance(body.get('host_usage'), list):
        samples.extend(body['host_usage'])
    if isinstance(body.get('user_usage'), list):
        samples.extend(body['user_usage'])
    if samples:
        try:
            from apps.billing.fup import record_usage_samples
            record_usage_samples(samples, router=router)
        except Exception:
            logging.getLogger(__name__).exception('FUP usage sample could not be recorded')
    return JsonResponse({'ok': True})


def _radius_api_authenticated(request):
    expected = settings.MIKROTIK_RADIUS_API_TOKEN
    authorization = request.headers.get('Authorization', '')
    supplied = authorization[7:].strip() if authorization.startswith('Bearer ') else ''
    return bool(expected and supplied and hmac.compare_digest(supplied, expected))


@never_cache
@csrf_exempt
@require_POST
def radius_authorize(request, client_identifier):
    if not settings.MIKROTIK_RADIUS_API_TOKEN:
        return JsonResponse({'detail': 'RADIUS API is not configured'}, status=503)
    if not _radius_api_authenticated(request):
        return JsonResponse({'detail': 'Unauthorized'}, status=401)

    from .radius import authorize_radius_user, radius_client_router
    router = radius_client_router(client_identifier)
    if router is None:
        return JsonResponse({'detail': 'Unknown RADIUS client'}, status=404)
    try:
        attributes = json.loads(request.body or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'detail': 'Invalid JSON'}, status=400)
    if not isinstance(attributes, dict):
        return JsonResponse({'detail': 'Request body must be an object'}, status=400)

    with tenant_context(router.tenant):
        router.last_radius_activity_at = timezone.now()
        router.save(update_fields=['last_radius_activity_at', 'updated_at'])
        result = authorize_radius_user(router, attributes)
    if result is None:
        return JsonResponse({'control': {'Auth-Type': 'Reject'}})
    return JsonResponse(result)


@never_cache
@csrf_exempt
@require_POST
def radius_accounting(request, client_identifier):
    if not settings.MIKROTIK_RADIUS_API_TOKEN:
        return JsonResponse({'detail': 'RADIUS API is not configured'}, status=503)
    if not _radius_api_authenticated(request):
        return JsonResponse({'detail': 'Unauthorized'}, status=401)

    from .radius import radius_client_router, record_radius_accounting
    router = radius_client_router(client_identifier)
    if router is None:
        return JsonResponse({'detail': 'Unknown RADIUS client'}, status=404)
    try:
        attributes = json.loads(request.body or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'detail': 'Invalid JSON'}, status=400)
    if not isinstance(attributes, dict):
        return JsonResponse({'detail': 'Request body must be an object'}, status=400)

    with tenant_context(router.tenant):
        recorded = record_radius_accounting(router, attributes)
        if not recorded:
            router.last_radius_activity_at = timezone.now()
            router.save(update_fields=['last_radius_activity_at', 'updated_at'])
            logger.warning('RADIUS accounting packet ignored for router id=%s.', router.pk)
    return HttpResponse(status=204)
