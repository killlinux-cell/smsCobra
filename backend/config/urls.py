from django.contrib import admin
from django.urls import include, path, re_path
from django.conf import settings
from django.views.generic import RedirectView
from django.http import HttpResponseForbidden
from django.views.static import serve as media_serve
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from accounts.views import ControllerFaceCheckinView, VigileFaceIdentifyView, VigileFaceLoginView

_ADMIN_ROLES = {"super_admin", "admin_societe", "superviseur"}
_PRIVATE_MEDIA_PREFIXES = ("id_documents/", "checkins/")


def protected_media(request, path):
    """Pièces d'identité et selfies de pointage : session admin uniquement."""
    normalized = (path or "").replace("\\", "/").lstrip("/")
    if not normalized or ".." in normalized.split("/"):
        return HttpResponseForbidden("Accès refusé.")
    if normalized.startswith(_PRIVATE_MEDIA_PREFIXES):
        user = request.user
        if not user.is_authenticated or getattr(user, "role", "") not in _ADMIN_ROLES:
            return HttpResponseForbidden("Accès refusé.")
    return media_serve(request, normalized, document_root=settings.MEDIA_ROOT)


urlpatterns = [
    # Racine du site : pas de page d'accueil dédiée → redirection vers le dashboard.
    path("", RedirectView.as_view(url="/dashboard/login/", permanent=False)),
    path("admin/", admin.site.urls),
    path("dashboard/", include("webadmin.urls")),
    path("api/v1/auth/login", TokenObtainPairView.as_view(), name="token_obtain_pair"),
    path("api/v1/auth/face-login", VigileFaceLoginView.as_view(), name="vigile_face_login"),
    path("api/v1/auth/face-identify", VigileFaceIdentifyView.as_view(), name="vigile_face_identify"),
    path(
        "api/v1/auth/controller-face-checkin",
        ControllerFaceCheckinView.as_view(),
        name="controller_face_checkin",
    ),
    path("api/v1/auth/refresh", TokenRefreshView.as_view(), name="token_refresh"),
    path("api/v1/", include("accounts.urls")),
    path("api/v1/assignments/", include("shifts.urls")),
    path("api/v1/checkins/", include("checkins.urls")),
    path("api/v1/admin/alerts/", include("alerts.urls")),
    path("api/v1/admin/reports/", include("reports.urls")),
    path("api/v1/admin/sites/", include("sites.urls")),
    path("api/v1/admin/vigiles/", include("accounts.urls_admin")),
    path("api/v1/admin/controllers/", include("accounts.urls_admin_controllers")),
    path("api/v1/admin/assignments/", include("shifts.urls_admin")),
]

# Fichiers uploadés. Les pièces d'identité et selfies de pointage exigent un admin.
urlpatterns += [
    re_path(r"^media/(?P<path>.*)$", protected_media, name="protected-media"),
]

if settings.DEBUG:
    urlpatterns += [
        re_path(r"^api/schema/?$", SpectacularAPIView.as_view(), name="schema"),
        re_path(
            r"^api/docs/?$",
            SpectacularSwaggerView.as_view(url_name="schema"),
            name="swagger-ui",
        ),
    ]
