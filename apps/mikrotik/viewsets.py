from rest_framework import serializers, viewsets
from rest_framework.permissions import BasePermission

from apps.core.permissions import HasRolePermission
from apps.mikrotik.models import InternetSession, MikroTikRouter
from apps.mikrotik.services import RadiusBackend, get_mikrotik_service
from apps.tenants.models import Tenant, TenantMembership


class TenantRouterReadPermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        tenant = getattr(request, 'tenant', None)
        if (
            not tenant
            or not user.is_authenticated
            or not getattr(user, 'is_staff_account', False)
        ):
            return False

        profile = getattr(user, 'staff_profile', None)
        if not profile or not profile.is_active_staff:
            return False
        if TenantMembership.objects.filter(
            tenant=tenant,
            user=user,
            is_active=True,
        ).exists():
            return True
        return Tenant.objects.exclude(status=Tenant.Status.CLOSED).count() == 1


class RouterStatusSerializer(serializers.ModelSerializer):
    health = serializers.SerializerMethodField()

    class Meta:
        model = MikroTikRouter
        fields = ('id', 'name', 'is_active', 'health')

    def get_health(self, router):
        backend = get_mikrotik_service(router)
        status = backend.test_connection()
        is_radius = isinstance(backend, RadiusBackend)
        last_signal_at = (
            router.last_radius_activity_at if is_radius else router.last_checked_at
        )
        if status.connected:
            state = 'ONLINE'
        elif last_signal_at:
            state = 'OFFLINE'
        else:
            state = 'UNKNOWN'

        if is_radius:
            active_sessions = InternetSession.objects.filter(
                router=router,
                status=InternetSession.Status.ACTIVE,
            ).count()
            active_users = None
            source = 'RADIUS'
        else:
            active_sessions = (
                len(router.cached_active_sessions)
                if status.connected and isinstance(router.cached_active_sessions, list)
                else None
            )
            active_users = (
                len(router.cached_active_users)
                if status.connected and isinstance(router.cached_active_users, list)
                else None
            )
            source = 'AGENT'

        age_seconds = None
        if last_signal_at:
            from django.utils import timezone

            age_seconds = max(0, int((timezone.now() - last_signal_at).total_seconds()))

        return {
            'status': state,
            'source': source,
            'detail': status.detail,
            'last_signal_at': last_signal_at,
            'signal_age_seconds': age_seconds,
            'active_users': active_users,
            'active_sessions': active_sessions,
        }


class RouterStatusViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = RouterStatusSerializer
    permission_classes = [HasRolePermission, TenantRouterReadPermission]
    required_permission = 'view_routers'

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        if tenant is None:
            return MikroTikRouter.objects.none()
        return MikroTikRouter.objects.filter(
            tenant=tenant,
            is_active=True,
        ).select_related('setup').order_by('name')
