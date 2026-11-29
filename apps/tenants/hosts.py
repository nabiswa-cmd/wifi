from urllib.parse import urlsplit

from django.conf import settings

from .models import Tenant


def resolve_tenant_host(host):
    if not isinstance(host, str) or not host or any(
        char in host for char in '/\\@#%?\r\n\t '
    ):
        return None
    try:
        parsed_host = urlsplit(f'//{host}')
        hostname = parsed_host.hostname
        parsed_host.port
        if parsed_host.username is not None or parsed_host.password is not None:
            return None
    except ValueError:
        return None
    if not hostname:
        return None
    hostname = hostname.rstrip('.').lower()

    tenant = Tenant.objects.filter(primary_domain__iexact=hostname).first()
    base_domain = settings.PLATFORM_BASE_DOMAIN
    if tenant is None and base_domain:
        if hostname in (base_domain, f'www.{base_domain}'):
            tenant = Tenant.objects.filter(
                slug=settings.PLATFORM_DEFAULT_TENANT_SLUG,
            ).first()
        else:
            suffix = f'.{base_domain}'
            if hostname.endswith(suffix):
                subdomain = hostname[:-len(suffix)]
                if subdomain and '.' not in subdomain:
                    tenant = Tenant.objects.filter(slug=subdomain).first()

    if tenant is None and not base_domain:
        candidates = Tenant.objects.exclude(status=Tenant.Status.CLOSED)
        if candidates.count() == 1:
            candidate = candidates.first()
            if candidate.primary_domain is None:
                tenant = candidate

    if tenant is None or tenant.status == Tenant.Status.CLOSED:
        return None
    return tenant
