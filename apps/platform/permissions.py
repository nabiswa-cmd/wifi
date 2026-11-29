from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission

from .services import feature_enabled


class FeatureFlagPermission(BasePermission):
    def has_permission(self, request, view):
        required_feature = getattr(view, 'required_feature', None)
        if required_feature is None:
            return True
        if not feature_enabled(getattr(request, 'tenant', None), required_feature):
            raise NotFound()
        return True
