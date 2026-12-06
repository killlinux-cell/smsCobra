import csv
import calendar
import logging
from collections import defaultdict
from urllib.parse import urlencode
from datetime import date, datetime, timedelta
from functools import wraps
from io import StringIO
from io import BytesIO
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError
from django.db.models import Count, Q, Sum
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from accounts.models import ControllerSiteAssignment, ControllerVisit, User
from alerts.models import LateAlert
from checkins.models import Checkin
from reports.activity_feed import build_activity_events
from reports.controller_visits import build_controller_visit_report, visits_on_local_day
from reports.models import AttendanceReport
from shifts.models import FixedPost, ShiftAssignment
from shifts.extra_cancel import ExtraCancelError, cancel_extra_reinforcement
from shifts.site_shift_times import shift_type_for_start_time
from shifts.services import ensure_assignments_for_horizon
from sites.models import Site

from alerts.firebase_init import is_firebase_initialized

from .forms import (
    AdminFcmTokenForm,
    ControllerCreationForm,
    ControllerUpdateForm,
    DispatchForm,
    RoulementAssignmentForm,
    RoulementCreationForm,
    RoulementCycleAnchorForm,
    ConvertVigileToRoulementForm,
    ConvertRoulementToVigileForm,
    ShiftAssignmentForm,
    SiteForm,
    VigileCreationForm,
    VigileUpdateForm,
)
from .templatetags.cobra_tags import ASSIGNMENT_STATUS_FR
from .alert_state import get_live_critical_alert_counts, get_live_critical_alert_summary

_logger = logging.getLogger(__name__)


def collect_recent_checkins(*, limit: int = 10) -> list[Checkin]:
    """Derniers pointages avec selfies (déduplique START/END par affectation)."""
    recent_raw = Checkin.objects.select_related(
        "guard", "assignment__site"
    ).order_by("-timestamp")[: max(limit * 5, 50)]
    rows: list[Checkin] = []
    seen_start_end: set[tuple[int, str]] = set()
    for checkin in recent_raw:
        if checkin.type in (Checkin.Type.START, Checkin.Type.END):
            key = (checkin.assignment_id, checkin.type)
            if key in seen_start_end:
                continue
            seen_start_end.add(key)
        rows.append(checkin)
        if len(rows) >= limit:
            break
    return rows


def _dashboard_map_payload(assignments_qs):
    """
    Marqueurs Leaflet : chaque affectation du jour (vigile au poste = coordonnées du site).
    Plusieurs vigiles sur le même site : léger décalage des marqueurs pour les distinguer.
    Cercles = périmètre géofence enregistré sur le site.
    """
    # Ne pas exclure les sites inactifs : sinon affectation visible ailleurs mais carte vide (incohérence).
    items = list(
        assignments_qs.select_related("site", "guard").order_by("site_id", "start_time")
    )
    if not items:
        return {"markers": [], "circles": []}

    by_site = defaultdict(list)
    for a in items:
        by_site[a.site_id].append(a)

    markers = []
    circles = []
    seen_circle_site = set()

    for _site_id, group in by_site.items():
        site = group[0].site
        if site.latitude is None or site.longitude is None:
            continue
        lat0 = float(site.latitude)
        lon0 = float(site.longitude)
        if site.id not in seen_circle_site:
            seen_circle_site.add(site.id)
            r_nom = int(site.geofence_radius_meters)
            r_margin = int(site.geofence_gps_margin_meters)
            circles.append(
                {
                    "lat": lat0,
                    "lng": lon0,
                    "radius_m": r_nom,
                    "margin_m": r_margin,
                    "effective_radius_m": r_nom + r_margin,
                    "site_name": site.name,
                    "address": site.address,
                    "site_active": site.is_active,
                }
            )
        for i, a in enumerate(group):
            lat = lat0 + i * 0.00022
            lon = lon0 + i * 0.00016
            markers.append(
                {
                    "id": a.id,
                    "lat": lat,
                    "lng": lon,
                    "site_lat": lat0,
                    "site_lng": lon0,
                    "site_name": a.site.name,
                    "address": a.site.address,
                    "site_active": a.site.is_active,
                    "guard_name": a.guard.display_name,
                    "start": a.start_time.strftime("%H:%M"),
                    "end": a.end_time.strftime("%H:%M"),
                    "status": a.status,
                    "status_fr": ASSIGNMENT_STATUS_FR.get(str(a.status), a.status),
                }
            )

    return {"markers": markers, "circles": circles}


def _reports_queryset(request):
    site_id = request.GET.get("site")
    report_date = request.GET.get("date")
    month_str = (request.GET.get("month") or "").strip()
    vigile_id = request.GET.get("vigile")
    qs = AttendanceReport.objects.select_related("site", "guard").order_by("-report_date", "site__name")
    if site_id and str(site_id).isdigit():
        qs = qs.filter(site_id=int(site_id))
    if vigile_id and str(vigile_id).isdigit():
        qs = qs.filter(guard_id=int(vigile_id))
    if report_date:
        qs = qs.filter(report_date=report_date)
    elif month_str:
        try:
            y_str, m_str = month_str.split("-", 1)
            qs = qs.filter(report_date__year=int(y_str), report_date__month=int(m_str))
        except (ValueError, IndexError):
            pass
    return qs


def _parse_activity_iso(iso_str: str | None) -> datetime | None:
    if not iso_str or not str(iso_str).strip():
        return None
    s = str(iso_str).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _vigile_month_bilan(guard_id: int, year: int, month: int) -> dict | None:
    """Synthèse indicative pour la paie / contrôle (non juridique)."""
    guard = User.objects.filter(id=guard_id, role=User.Role.VIGILE).first()
    if not guard:
        return None
    reports = AttendanceReport.objects.filter(
        guard_id=guard_id,
        report_date__year=year,
        report_date__month=month,
    ).select_related("site")
    n_reports = reports.count()
    n_with_start = reports.exclude(started_at__isnull=True).count()
    n_with_end = reports.exclude(ended_at__isnull=True).count()
    n_late = reports.filter(was_late=True).count()
    n_absent = reports.filter(was_absent=True).count()
    n_no_end = reports.filter(started_at__isnull=False, ended_at__isnull=True).count()
    n_full_day = reports.filter(
        started_at__isnull=False,
        ended_at__isnull=False,
        was_absent=False,
    ).count()

    assign_qs = ShiftAssignment.objects.filter(
        guard_id=guard_id,
        shift_date__year=year,
        shift_date__month=month,
    )
    n_assign = assign_qs.count()
    n_missed = assign_qs.filter(status=ShiftAssignment.Status.MISSED).count()
    n_completed = assign_qs.filter(status=ShiftAssignment.Status.COMPLETED).count()
    n_extra = assign_qs.filter(status=ShiftAssignment.Status.EXTRA).count()
    n_scheduled = assign_qs.filter(status=ShiftAssignment.Status.SCHEDULED).count()
    n_replaced = assign_qs.filter(status=ShiftAssignment.Status.REPLACED).count()

    points: list[tuple[str, str]] = []
    if n_late:
        points.append(
            (
                "warning",
                f"{n_late} jour(s) avec retard enregistré à la prise de service — à qualifier avec le règlement interne.",
            )
        )
    if n_absent:
        points.append(
            (
                "danger",
                f"{n_absent} jour(s) compté(s) absent(s) (fin anticipée, fin non pointée ou pas de prise de service).",
            )
        )
    if n_no_end:
        points.append(
            (
                "danger",
                f"{n_no_end} jour(s) avec début pointé mais sans fin de service — vérifier les heures réelles avant toute retenue sur salaire.",
            )
        )
    if n_missed:
        points.append(
            (
                "danger",
                f"{n_missed} affectation(s) marquée(s) « manquée » sur la période.",
            )
        )
    if n_assign and n_with_start < n_assign:
        delta = n_assign - n_with_start
        points.append(
            (
                "warning",
                f"{delta} affectation(s) planifiée(s) sans rapport de pointage avec début ce mois-ci (écarts à contrôler).",
            )
        )

    return {
        "guard": guard,
        "year": year,
        "month": month,
        "n_reports": n_reports,
        "n_with_start": n_with_start,
        "n_with_end": n_with_end,
        "n_full_day": n_full_day,
        "n_late": n_late,
        "n_absent": n_absent,
        "n_no_end": n_no_end,
        "n_assign": n_assign,
        "n_missed": n_missed,
        "n_completed": n_completed,
        "n_scheduled": n_scheduled,
        "n_replaced": n_replaced,
        "points": points,
    }


def _checkins_queryset(request):
    qs = Checkin.objects.select_related("guard", "assignment__site").order_by("-timestamp")
    site_id = request.GET.get("site")
    day = request.GET.get("date")
    if site_id and str(site_id).isdigit():
        qs = qs.filter(assignment__site_id=int(site_id))
    if day:
        try:
            d = datetime.strptime(day, "%Y-%m-%d").date()
            qs = qs.filter(timestamp__date=d)
        except ValueError:
            pass
    return qs


def _is_admin_role(user) -> bool:
    return user.is_authenticated and getattr(user, "role", "") in {
        "super_admin",
        "admin_societe",
        "superviseur",
    }


def _can_adjust_attendance(user) -> bool:
    """Correction rétroactive présence/absence : réservée au dirigeant, pas au superviseur terrain."""
    return user.is_authenticated and getattr(user, "role", "") in {
        User.Role.SUPER_ADMIN,
        User.Role.ADMIN_SOCIETE,
    }


def _add_validation_errors_to_form(form, exc: ValidationError) -> None:
    """Ajoute une ValidationError modèle ; champs absents du formulaire → non_field_errors."""
    if hasattr(exc, "message_dict"):
        for field, errs in exc.message_dict.items():
            if field == "__all__" or field not in form.fields:
                form.add_error(None, errs)
            else:
                form.add_error(field, errs)
    else:
        form.add_error(None, exc.messages)


def admin_web_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{settings.LOGIN_URL}?next={request.path}")
        if not _is_admin_role(request.user):
            return HttpResponseForbidden("Accès refusé.")
        return view_func(request, *args, **kwargs)

    return wrapper


_MAX_MAP_TILE_ZOOM = 19


def _map_tile_coords_valid(z: int, x: int, y: int) -> bool:
    if z < 0 or z > _MAX_MAP_TILE_ZOOM:
        return False
    n = 1 << z
    return 0 <= x < n and 0 <= y < n


@admin_web_required
def map_tile_proxy_view(request, z: int, x: int, y: int):
    """
    Sert les tuiles OSM en « même origine » que l’admin : le navigateur ne contacte plus
    tile.openstreetmap.* / cartocdn (souvent bloqués par proxy / pare-feu / politique réseau).
    """
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen

    if not _map_tile_coords_valid(z, x, y):
        return HttpResponse(status=404)

    cache_key = f"cobra:maptile:osm:{z}:{x}:{y}"
    blob = cache.get(cache_key)
    if blob is None:
        urls = (
            f"https://tile.openstreetmap.org/{z}/{x}/{y}.png",
            f"https://a.tile.openstreetmap.fr/osmfr/{z}/{x}/{y}.png",
        )
        blob = None
        for url in urls:
            try:
                req = Request(
                    url,
                    headers={
                        "User-Agent": "SMSProtection/1.0 (admin map tile proxy)",
                        "Accept": "image/png,*/*",
                    },
                )
                with urlopen(req, timeout=15) as resp:
                    blob = resp.read()
                if blob and 100 < len(blob) < 3_000_000:
                    break
            except (HTTPError, URLError, OSError, ValueError):
                blob = None
        if not blob:
            return HttpResponse("Tuile indisponible (serveur OSM injoignable).", status=502, content_type="text/plain")
        cache.set(cache_key, blob, timeout=86400)

    response = HttpResponse(blob, content_type="image/png")
    response["Cache-Control"] = "public, max-age=86400"
    return response


def login_view(request):
    if request.user.is_authenticated and _is_admin_role(request.user):
        return redirect("webadmin-dashboard")
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user is not None and _is_admin_role(user):
            login(request, user)
            nxt = request.GET.get("next") or "webadmin-dashboard"
            return redirect(nxt)
        messages.error(
            request,
            "Identifiants incorrects ou votre compte n'a pas accès à l'espace d'administration.",
        )
    return render(request, "webadmin/login.html")


@login_required
def logout_view(request):
    logout(request)
    messages.info(request, "Vous êtes déconnecté.")
    return redirect("webadmin-login")


@admin_web_required
def notifications_push_view(request):
    if request.method == "POST" and request.POST.get("action") == "clear":
        request.user.fcm_token = ""
        request.user.save(update_fields=["fcm_token"])
        messages.success(request, "Token FCM supprimé.")
        return redirect("webadmin-notifications-push")

    if request.method == "POST":
        form = AdminFcmTokenForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(
                request,
                "Token FCM enregistré. Les prochaines alertes pourront vous être envoyées sur cet appareil.",
            )
            return redirect("webadmin-notifications-push")
    else:
        form = AdminFcmTokenForm(instance=request.user)

    return render(
        request,
        "webadmin/notifications_push.html",
        {
            "page_title": "Notifications push",
            "nav_active": "notifications",
            "form": form,
            "fcm_backend_ready": is_firebase_initialized(),
        },
    )


@admin_web_required
@never_cache
def dashboard_view(request):
    # Date « métier » = fuseau Django (Africa/Abidjan), pas la date OS du serveur.
    today = timezone.localdate()
    assignments = ShiftAssignment.objects.filter(shift_date=today)
    kpi_counts = assignments.aggregate(
        total=Count("id"),
        extra=Count("id", filter=Q(status=ShiftAssignment.Status.EXTRA)),
        scheduled=Count("id", filter=Q(status=ShiftAssignment.Status.SCHEDULED)),
        replaced=Count("id", filter=Q(status=ShiftAssignment.Status.REPLACED)),
        roulement=Count("id", filter=Q(status=ShiftAssignment.Status.ROULEMENT)),
        rest=Count("id", filter=Q(status=ShiftAssignment.Status.REST)),
        completed=Count("id", filter=Q(status=ShiftAssignment.Status.COMPLETED)),
        missed=Count("id", filter=Q(status=ShiftAssignment.Status.MISSED)),
    )
    open_alerts_today = LateAlert.objects.filter(
        status=LateAlert.Status.OPEN,
        triggered_at__date=today,
    ).select_related("assignment", "assignment__site", "assignment__guard")
    open_alerts_all_count = LateAlert.objects.filter(status=LateAlert.Status.OPEN).count()
    reports = (
        AttendanceReport.objects.filter(report_date=today)
        .select_related("site", "guard")
        .order_by("site__name", "guard__username")[:20]
    )
    controller_visits_today = (
        visits_on_local_day(
            ControllerVisit.objects.select_related("controller", "site"),
            today,
        )
        .order_by("-visited_at")[:25]
    )
    recent_checkins = collect_recent_checkins(limit=10)
    map_qs = assignments.select_related("site", "guard").order_by("site__name", "start_time")
    dashboard_map_data = _dashboard_map_payload(map_qs)

    tile_path = reverse("webadmin-map-tiles", kwargs={"z": 0, "x": 0, "y": 0})
    map_tile_url = tile_path.replace("/0/0/0.png", "/{z}/{x}/{y}.png")

    active_sites = Site.objects.filter(is_active=True)
    staff_targets = active_sites.aggregate(
        day=Sum("day_staff_required"),
        night=Sum("night_staff_required"),
    )
    titulaires_jour = FixedPost.objects.filter(
        is_active=True, shift_type=FixedPost.ShiftType.DAY
    ).count()
    titulaires_nuit = FixedPost.objects.filter(
        is_active=True, shift_type=FixedPost.ShiftType.NIGHT
    ).count()

    context = {
        "page_title": "Tableau de bord",
        "nav_active": "dashboard",
        "today": today,
        "dashboard_map_data": dashboard_map_data,
        "map_tile_url": map_tile_url,
        "kpi": {
            "total": kpi_counts["total"],
            "extra": kpi_counts["extra"],
            "scheduled": kpi_counts["scheduled"],
            "replaced": kpi_counts["replaced"],
            "roulement": kpi_counts["roulement"],
            "rest": kpi_counts["rest"],
            "completed": kpi_counts["completed"],
            "missed": kpi_counts["missed"],
            "open_alerts": open_alerts_today.count(),
            "open_alerts_all": open_alerts_all_count,
            "sites": active_sites.count(),
            "vigiles": User.objects.filter(role=User.Role.VIGILE).count(),
            "controleurs": User.objects.filter(role=User.Role.CONTROLEUR, is_active=True).count(),
            "controller_visits_today": controller_visits_today.count(),
            "day_staff": int(staff_targets["day"] or 0),
            "night_staff": int(staff_targets["night"] or 0),
            "titulaires_jour": titulaires_jour,
            "titulaires_nuit": titulaires_nuit,
        },
        "alerts": open_alerts_today.order_by("-triggered_at")[:8],
        "reports": reports,
        "today_assignments": assignments.select_related("site", "guard").order_by("start_time")[:12],
        "recent_checkins": recent_checkins,
        "controller_visits_today": controller_visits_today,
        "dashboard_ack_next": reverse("webadmin-dashboard"),
    }
    return render(request, "webadmin/dashboard.html", context)


@admin_web_required
def sites_list_view(request):
    search_q = (request.GET.get("q") or "").strip()
    sites = Site.objects.all().order_by("name")
    if search_q:
        sites = sites.filter(
            Q(name__icontains=search_q)
            | Q(address__icontains=search_q)
            | Q(site_manager_name__icontains=search_q)
            | Q(site_manager_phone__icontains=search_q)
            | Q(site_sms_phone__icontains=search_q)
        )
    form = SiteForm()
    if request.method == "POST":
        form = SiteForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Site enregistré avec succès.")
            preserve = (request.POST.get("preserve_q") or "").strip()
            if preserve:
                return redirect(f"{reverse('webadmin-sites')}?{urlencode({'q': preserve})}")
            return redirect("webadmin-sites")
    return render(
        request,
        "webadmin/sites.html",
        {
            "page_title": "Sites",
            "nav_active": "sites",
            "sites": sites,
            "form": form,
            "search_q": search_q,
        },
    )


@admin_web_required
@never_cache
def site_detail_view(request, pk):
    site = get_object_or_404(Site.objects.all(), pk=pk)
    today = timezone.localdate()
    date_from = today - timedelta(days=30)
    date_to = today + timedelta(days=90)

    fixed_posts = list(
        FixedPost.objects.filter(site=site, is_active=True)
        .select_related("titular_guard", "replacement_guard", "suspended_titular_guard")
        .order_by("shift_type")
    )

    from shifts.slot_occupancy import purge_orphaned_scheduled_for_slot

    for shift_type, required_attr in (
        (FixedPost.ShiftType.DAY, "day_staff_required"),
        (FixedPost.ShiftType.NIGHT, "night_staff_required"),
    ):
        purge_orphaned_scheduled_for_slot(
            site_id=site.pk,
            shift_type=shift_type,
            from_date=today,
        )

    from shifts.site_shift_times import slot_label as site_slot_label

    fixed_post_rows: list[dict] = []
    posts_by_type: dict[str, list] = {FixedPost.ShiftType.DAY: [], FixedPost.ShiftType.NIGHT: []}
    for fp in fixed_posts:
        posts_by_type.setdefault(fp.shift_type, []).append(fp)
    for shift_type, required_attr in (
        (FixedPost.ShiftType.DAY, "day_staff_required"),
        (FixedPost.ShiftType.NIGHT, "night_staff_required"),
    ):
        required = site.staff_required_for_shift(shift_type)
        if required <= 0:
            continue
        filled = posts_by_type.get(shift_type, [])
        label = site_slot_label(site, shift_type)
        for fp in filled:
            fixed_post_rows.append({"kind": "filled", "fp": fp, "label": label})
        for _ in range(max(0, required - len(filled))):
            fixed_post_rows.append(
                {
                    "kind": "vacant",
                    "shift_type": shift_type,
                    "label": label,
                }
            )

    assignments_qs = ShiftAssignment.objects.filter(
        site=site, shift_date__gte=date_from, shift_date__lte=date_to
    ).select_related("guard", "original_guard")
    assignments_total = assignments_qs.count()
    assignments = list(assignments_qs.order_by("shift_date", "start_time")[:250])

    def _shift_label(fp: FixedPost) -> str:
        if fp.shift_type == FixedPost.ShiftType.DAY:
            return "jour"
        if fp.shift_type == FixedPost.ShiftType.NIGHT:
            return "nuit"
        return fp.get_shift_type_display()

    guards_map: dict[int, dict] = {}

    def note_role(user, label: str) -> None:
        if user is None:
            return
        entry = guards_map.setdefault(user.id, {"user": user, "roles": set()})
        entry["roles"].add(label)

    for fp in fixed_posts:
        lab = _shift_label(fp)
        note_role(fp.titular_guard, f"Titulaire — {lab}")
        if fp.suspended_titular_guard_id:
            note_role(fp.suspended_titular_guard, f"Titulaire suspendu — {lab}")
        if fp.replacement_guard_id:
            if fp.replacement_active:
                note_role(fp.replacement_guard, f"Remplaçant en poste — {lab}")
            else:
                note_role(fp.replacement_guard, f"Remplaçant désigné — {lab}")

    from webadmin.site_guard_roles import (
        enrich_guard_roles_from_assignments,
        is_current_site_presence,
        sort_role_labels,
    )

    enrich_guard_roles_from_assignments(
        fixed_posts,
        assignments_qs,
        today=today,
        note_role=note_role,
    )

    status_counters: dict[int, dict[str, int]] = defaultdict(
        lambda: {"planifie": 0, "extra": 0, "termine": 0, "manque": 0, "remplace_statut": 0}
    )
    guard_ids_seen: set[int] = set(guards_map.keys())

    for a in assignments_qs.iterator(chunk_size=200):
        guard_ids_seen.add(a.guard_id)
        bucket = status_counters[a.guard_id]
        if a.status == ShiftAssignment.Status.SCHEDULED:
            bucket["planifie"] += 1
        elif a.status == ShiftAssignment.Status.EXTRA:
            bucket["extra"] += 1
        elif a.status == ShiftAssignment.Status.COMPLETED:
            bucket["termine"] += 1
        elif a.status == ShiftAssignment.Status.MISSED:
            bucket["manque"] += 1
        elif a.status == ShiftAssignment.Status.REPLACED:
            bucket["remplace_statut"] += 1

    attendance_by_guard: dict[int, dict[str, int]] = defaultdict(lambda: {"pointes": 0, "retards": 0})
    for r in AttendanceReport.objects.filter(
        site=site,
        report_date__gte=date_from,
        report_date__lte=date_to,
    ).only("guard_id", "started_at", "ended_at", "was_late", "was_absent"):
        guard_ids_seen.add(r.guard_id)
        if r.started_at is not None and r.ended_at is not None and not r.was_absent:
            attendance_by_guard[r.guard_id]["pointes"] += 1
        if r.was_late:
            attendance_by_guard[r.guard_id]["retards"] += 1

    users_by_id = {
        u.id: u
        for u in User.objects.filter(id__in=guard_ids_seen).only(
            "id", "username", "first_name", "last_name", "email"
        )
    }

    guard_rows = []
    for uid in sorted(
        guard_ids_seen,
        key=lambda i: (users_by_id.get(i).get_full_name() or users_by_id.get(i).username).lower()
        if users_by_id.get(i)
        else "",
    ):
        u = users_by_id.get(uid)
        if u is None:
            continue
        roles = sort_role_labels(list(guards_map.get(uid, {}).get("roles", [])))
        c = status_counters.get(
            uid,
            {
                "planifie": 0,
                "extra": 0,
                "termine": 0,
                "manque": 0,
                "remplace_statut": 0,
            },
        )
        att = attendance_by_guard.get(uid, {"pointes": 0, "retards": 0})
        guard_rows.append(
            {
                "user": u,
                "roles": roles,
                "planifie": c["planifie"],
                "extra": c.get("extra", 0),
                "termine": c["termine"],
                "manque": c["manque"],
                "remplace_statut": c["remplace_statut"],
                "pointes": att["pointes"],
                "retards": att["retards"],
            }
        )

    guard_rows_current = [row for row in guard_rows if is_current_site_presence(row["roles"])]
    guard_rows_history = [row for row in guard_rows if not is_current_site_presence(row["roles"])]

    site_controller_visits = list(
        ControllerVisit.objects.filter(site=site)
        .select_related("controller")
        .order_by("-visited_at")[:2000]
    )

    extras_on_site = (
        ShiftAssignment.objects.filter(
            site=site,
            status=ShiftAssignment.Status.EXTRA,
            shift_date__gte=today,
        )
        .select_related("guard")
        .order_by("shift_date", "start_time")
    )
    extras_grouped: dict = {}
    for ex in extras_on_site:
        key = (ex.guard_id, ex.start_time)
        if key not in extras_grouped:
            extras_grouped[key] = {
                "guard": ex.guard,
                "start_time": ex.start_time,
                "end_time": ex.end_time,
                "first_date": ex.shift_date,
                "last_date": ex.shift_date,
                "count": 1,
            }
        else:
            extras_grouped[key]["last_date"] = ex.shift_date
            extras_grouped[key]["count"] += 1
    site_extras = sorted(extras_grouped.values(), key=lambda r: r["first_date"])

    return render(
        request,
        "webadmin/site_detail.html",
        {
            "page_title": site.name,
            "nav_active": "sites",
            "site": site,
            "fixed_posts": fixed_posts,
            "fixed_post_rows": fixed_post_rows,
            "assignments": assignments,
            "assignments_total": assignments_total,
            "guard_rows": guard_rows_current,
            "guard_rows_current": guard_rows_current,
            "guard_rows_history": guard_rows_history,
            "assignments_date_from": date_from,
            "assignments_date_to": date_to,
            "site_controller_visits": site_controller_visits,
            "site_extras": site_extras,
        },
    )


@admin_web_required
def site_edit_view(request, pk):
    site = get_object_or_404(Site, pk=pk)
    if request.method == "POST":
        form = SiteForm(request.POST, instance=site)
        if form.is_valid():
            form.save()
            from webadmin.system_refresh import refresh_site_planning

            purged = refresh_site_planning(site_id=site.pk)
            msg = "Site mis à jour."
            if purged:
                msg += f" {purged} planification(s) orpheline(s) retirée(s)."
            messages.success(request, msg)
            return redirect("webadmin-sites")
    else:
        form = SiteForm(instance=site)
    return render(
        request,
        "webadmin/site_form.html",
        {
            "page_title": f"Modifier — {site.name}",
            "nav_active": "sites",
            "form": form,
            "site": site,
        },
    )


@admin_web_required
def site_delete_view(request, pk):
    site = get_object_or_404(Site, pk=pk)
    if request.method == "POST":
        name = site.name
        site.delete()
        messages.success(request, f"Le site « {name} » a été supprimé.")
        return redirect("webadmin-sites")
    return render(
        request,
        "webadmin/site_confirm_delete.html",
        {"page_title": "Supprimer un site", "nav_active": "sites", "site": site},
    )


def _vigile_search_filter(term: str) -> Q:
    """Recherche texte sur la fiche vigile, y compris niveau d'études et taille."""
    q = (
        Q(username__icontains=term)
        | Q(first_name__icontains=term)
        | Q(last_name__icontains=term)
        | Q(email__icontains=term)
        | Q(phone_number__icontains=term)
        | Q(domicile__icontains=term)
        | Q(aval__icontains=term)
        | Q(education_level__icontains=term)
    )
    term_l = term.lower()
    for value, label in User.EducationLevel.choices:
        if term_l in label.lower():
            q |= Q(education_level=value)
    if term.isdigit():
        q |= Q(height_cm=int(term))
    return q


@admin_web_required
def vigiles_list_view(request):
    vigiles = User.objects.filter(role=User.Role.VIGILE).order_by("username")
    search_q = (request.GET.get("q") or "").strip()
    if search_q:
        vigiles = vigiles.filter(_vigile_search_filter(search_q))
    form = VigileCreationForm()
    if request.method == "POST":
        form = VigileCreationForm(request.POST, request.FILES)
        if form.is_valid():
            form.save()
            messages.success(request, "Vigile créé. Il peut désormais pointer via reconnaissance faciale.")
            if search_q:
                return redirect(f"{reverse('webadmin-vigiles')}?{urlencode({'q': search_q})}")
            return redirect("webadmin-vigiles")
    return render(
        request,
        "webadmin/vigiles.html",
        {
            "page_title": "Vigiles",
            "nav_active": "vigiles",
            "vigiles": vigiles,
            "search_q": search_q,
            "form": form,
        },
    )


def _parse_presence_date(raw: str):
    """Date de référence pour la présence contrôleurs (fuseau métier)."""
    today = timezone.localdate()
    if not raw:
        return today
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
    except ValueError:
        return today



@admin_web_required
def controllers_list_view(request):
    presence_date = _parse_presence_date(request.GET.get("jour", ""))
    controllers = (
        User.objects.filter(role=User.Role.CONTROLEUR)
        .prefetch_related("controller_site_assignments__site")
        .order_by("first_name", "last_name", "username")
    )
    search_q = (request.GET.get("q") or "").strip()
    if search_q:
        controllers = controllers.filter(
            Q(username__icontains=search_q)
            | Q(first_name__icontains=search_q)
            | Q(last_name__icontains=search_q)
            | Q(email__icontains=search_q)
            | Q(phone_number__icontains=search_q)
        )

    form = ControllerCreationForm()
    if request.method == "POST":
        form = ControllerCreationForm(request.POST, request.FILES)
        if form.is_valid():
            form.save()
            messages.success(request, "Contrôleur enregistré avec ses sites autorisés.")
            return redirect("webadmin-controllers")

    day_visits_qs = visits_on_local_day(
        ControllerVisit.objects.select_related("site"),
        presence_date,
    )
    visits_on_day = {
        row["controller_id"]: row["n"]
        for row in day_visits_qs.values("controller_id").annotate(n=Count("id"))
    }

    last_visit_on_day: dict[int, ControllerVisit] = {}
    for visit in day_visits_qs.order_by("controller_id", "-visited_at"):
        if visit.controller_id not in last_visit_on_day:
            last_visit_on_day[visit.controller_id] = visit

    visits_by_controller = defaultdict(list)
    for visit in day_visits_qs.order_by("-visited_at")[:400]:
        bucket = visits_by_controller[visit.controller_id]
        if len(bucket) < 4:
            bucket.append(visit)

    controller_rows = []
    present_count = 0
    for c in controllers:
        last_visit = last_visit_on_day.get(c.id)
        visits_day = visits_on_day.get(c.id, 0)
        if visits_day > 0:
            present_count += 1
        recent = visits_by_controller.get(c.id, [])
        extra_recent_count = max(0, len(recent) - 1) if recent else 0
        controller_rows.append(
            {
                "controller": c,
                "last_visit": last_visit,
                "recent_visits": recent,
                "extra_recent_count": extra_recent_count,
                "visits_on_presence_date": visits_day,
                "present_on_date": visits_day > 0,
                "last_visit_at": last_visit.visited_at if last_visit else None,
            }
        )

    return render(
        request,
        "webadmin/controllers.html",
        {
            "page_title": "Contrôleurs",
            "nav_active": "controllers",
            "controller_rows": controller_rows,
            "controllers_total": len(controller_rows),
            "controllers_present": present_count,
            "form": form,
            "search_q": search_q,
            "presence_date": presence_date,
            "presence_is_today": presence_date == timezone.localdate(),
        },
    )


@admin_web_required
def controller_detail_view(request, pk):
    controller = get_object_or_404(User.objects.filter(role=User.Role.CONTROLEUR), pk=pk)
    list_qs = request.GET.urlencode()
    if request.method == "POST":
        form = ControllerUpdateForm(request.POST, request.FILES, instance=controller)
        if form.is_valid():
            form.save()
            messages.success(request, "Fiche du contrôleur mise à jour.")
            redir = reverse("webadmin-controller-detail", args=[pk])
            if list_qs:
                redir = f"{redir}?{list_qs}"
            return redirect(redir)
    else:
        form = ControllerUpdateForm(instance=controller)

    presence_date = _parse_presence_date(request.GET.get("jour", ""))
    visits_on_day = list(
        visits_on_local_day(
            ControllerVisit.objects.filter(controller=controller).select_related("site"),
            presence_date,
        ).order_by("-visited_at")
    )
    visit_history = (
        ControllerVisit.objects.filter(controller=controller)
        .select_related("site")
        .order_by("-visited_at")[:80]
    )

    return render(
        request,
        "webadmin/controller_detail.html",
        {
            "page_title": f"Contrôleur — {controller.username}",
            "nav_active": "controllers",
            "controller": controller,
            "form": form,
            "controllers_list_querystring": list_qs,
            "presence_date": presence_date,
            "presence_is_today": presence_date == timezone.localdate(),
            "visits_on_day": visits_on_day,
            "visit_history": visit_history,
        },
    )


@admin_web_required
def controller_delete_view(request, pk):
    controller = get_object_or_404(User.objects.filter(role=User.Role.CONTROLEUR), pk=pk)
    list_qs = request.GET.urlencode()
    from webadmin.controller_delete import delete_controller, get_controller_delete_context

    delete_ctx = get_controller_delete_context(controller)

    if request.method == "POST":
        label = controller.get_full_name().strip() or controller.username
        delete_controller(controller)
        messages.success(request, f"Le contrôleur {label} a été supprimé définitivement.")
        redir = reverse("webadmin-controllers")
        if list_qs:
            redir = f"{redir}?{list_qs}"
        return redirect(redir)

    return render(
        request,
        "webadmin/controller_confirm_delete.html",
        {
            "page_title": "Supprimer un contrôleur",
            "nav_active": "controllers",
            "controller": controller,
            "delete_ctx": delete_ctx,
            "controllers_list_querystring": list_qs,
        },
    )


def _uploaded_file_kind(file_field) -> str | None:
    """Pour l'affichage : aperçu image vs lien PDF."""
    if not file_field:
        return None
    name = file_field.name.lower()
    if name.endswith(".pdf"):
        return "pdf"
    if name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff")):
        return "image"
    return "file"


@admin_web_required
def vigile_detail_view(request, pk):
    vigile = get_object_or_404(User.objects.filter(role=User.Role.VIGILE), pk=pk)
    list_qs = request.GET.urlencode()
    if request.method == "POST":
        form = VigileUpdateForm(request.POST, request.FILES, instance=vigile)
        if form.is_valid():
            form.save()
            messages.success(request, "Fiche du vigile mise à jour.")
            redir = reverse("webadmin-vigile-detail", args=[pk])
            if list_qs:
                redir = f"{redir}?{list_qs}"
            return redirect(redir)
    else:
        form = VigileUpdateForm(instance=vigile)
    from webadmin.vigile_placement import build_vigile_placement
    from accounts.roulement_convert import vigile_is_in_roulement_pool
    from accounts.roulement_eligibility import vigile_is_active_titular

    placement = build_vigile_placement(vigile)
    today = timezone.localdate()
    roulement_cycle = None
    if vigile.is_roulement:
        from shifts.roulement_cycle import (
            build_guard_calendar,
            cycle_label,
            guard_cycle_anchor,
            is_rest_day,
        )

        anchor = guard_cycle_anchor(vigile)
        roulement_cycle = {
            "anchor": anchor,
            "today_label": cycle_label(today, anchor) if anchor else None,
            "is_rest_today": is_rest_day(today, anchor) if anchor else False,
            "days": build_guard_calendar(vigile, start=today, days=14, today=today),
        }
    return render(
        request,
        "webadmin/vigile_detail.html",
        {
            "page_title": f"Vigile — {vigile.username}",
            "nav_active": "vigiles",
            "vigile": vigile,
            "form": form,
            "id_document_kind": _uploaded_file_kind(vigile.id_document),
            "id_document_verso_kind": _uploaded_file_kind(vigile.id_document_verso),
            "vigiles_list_querystring": list_qs,
            "placement": placement,
            "can_convert_roulement": (
                not vigile.is_roulement and not vigile_is_active_titular(vigile)
            ),
            "can_restore_from_roulement": vigile_is_in_roulement_pool(vigile),
            "vigile_is_titular": vigile_is_active_titular(vigile),
            "roulement_cycle": roulement_cycle,
        },
    )


@admin_web_required
@require_POST
def convert_vigile_to_roulement_view(request, pk):
    vigile = get_object_or_404(User.objects.filter(role=User.Role.VIGILE, is_roulement=False), pk=pk)
    list_qs = request.GET.urlencode()
    from accounts.roulement_convert import convert_vigile_to_roulement

    try:
        vigile = convert_vigile_to_roulement(vigile, actor=request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        redir = reverse("webadmin-vigile-detail", args=[pk])
        if list_qs:
            redir = f"{redir}?{list_qs}"
        return redirect(redir)

    messages.success(
        request,
        f"{vigile.display_name} est maintenant en roulement ({vigile.username}). "
        "Planifiez ses missions depuis la section Roulement.",
    )
    redir = reverse("webadmin-roulement")
    return redirect(redir)


@admin_web_required
@require_POST
def convert_roulement_to_vigile_view(request, pk):
    vigile = get_object_or_404(User.objects.filter(role=User.Role.VIGILE), pk=pk)
    list_qs = request.GET.urlencode()
    from accounts.roulement_convert import convert_roulement_to_vigile

    try:
        vigile = convert_roulement_to_vigile(vigile, actor=request.user)
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
        redir = reverse("webadmin-vigile-detail", args=[pk])
        if list_qs:
            redir = f"{redir}?{list_qs}"
        return redirect(redir)

    messages.success(
        request,
        f"{vigile.display_name} n'est plus en roulement ({vigile.username}). "
        "Vous pouvez le fixer comme titulaire depuis Affectations.",
    )
    redir = reverse("webadmin-vigile-detail", args=[vigile.pk])
    if list_qs:
        redir = f"{redir}?{list_qs}"
    return redirect(redir)


@admin_web_required
def roulement_titulars_json_view(request):
    """Liste les titulaires d'un site/créneau pour le formulaire de planification."""
    from shifts.roulement_relief import titulars_for_site_shift

    site_id = request.GET.get("site")
    shift_type = (request.GET.get("shift_type") or "").strip()
    site = Site.objects.filter(pk=site_id, is_active=True).first() if site_id else None
    if not site or shift_type not in ("day", "night"):
        return JsonResponse({"titulars": [], "staff_required": 0, "ok": False})
    titulars = [
        {"id": u.pk, "label": u.display_name}
        for u in titulars_for_site_shift(site, shift_type)
    ]
    return JsonResponse(
        {
            "ok": True,
            "titulars": titulars,
            "staff_required": site.staff_required_for_shift(shift_type),
            "site_name": site.name,
        }
    )


@admin_web_required
def roulement_list_view(request):
    today = timezone.localdate()
    horizon = today + timedelta(days=14)
    from shifts.roulement_cycle import build_team_calendars

    roulements = User.objects.filter(
        role=User.Role.VIGILE,
        is_roulement=True,
    ).order_by("username")
    upcoming_assignments = (
        ShiftAssignment.objects.filter(
            status=ShiftAssignment.Status.ROULEMENT,
            shift_date__gte=today,
            shift_date__lte=horizon,
        )
        .select_related("guard", "site", "original_guard")
        .order_by("shift_date", "site__name", "start_time")
    )
    from reports.models import RoulementChangeLog

    roulement_logs = (
        RoulementChangeLog.objects.select_related(
            "site", "rlt_guard", "relieved_guard", "actor"
        )
        .order_by("-occurred_at")[:40]
    )
    create_form = RoulementCreationForm()
    convert_form = ConvertVigileToRoulementForm()
    restore_form = ConvertRoulementToVigileForm()
    plan_form = RoulementAssignmentForm(initial={"shift_date": today, "roulement_days": 1}, actor=None)
    anchor_form = RoulementCycleAnchorForm(initial={"cycle_anchor": today})
    team_calendars = build_team_calendars(roulements, start=today, days=14)
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action == "create_rlt":
            create_form = RoulementCreationForm(request.POST, request.FILES)
            if create_form.is_valid():
                create_form.save()
                messages.success(
                    request,
                    "Vigile roulement créé. Planifiez ses affectations ci-dessous.",
                )
                return redirect("webadmin-roulement")
        elif action == "convert_vigile":
            convert_form = ConvertVigileToRoulementForm(request.POST)
            if convert_form.is_valid():
                from accounts.roulement_convert import convert_vigile_to_roulement

                vigile = convert_form.cleaned_data["vigile"]
                try:
                    vigile = convert_vigile_to_roulement(vigile, actor=request.user)
                except ValidationError as exc:
                    messages.error(request, exc.messages[0])
                else:
                    messages.success(
                        request,
                        f"{vigile.display_name} est passé en roulement ({vigile.username}). "
                        "Planifiez ses missions ci-dessous.",
                    )
                    return redirect("webadmin-roulement")
        elif action == "restore_vigile":
            restore_form = ConvertRoulementToVigileForm(request.POST)
            if restore_form.is_valid():
                from accounts.roulement_convert import convert_roulement_to_vigile

                vigile = restore_form.cleaned_data["guard"]
                try:
                    vigile = convert_roulement_to_vigile(vigile, actor=request.user)
                except ValidationError as exc:
                    messages.error(request, exc.messages[0] if exc.messages else str(exc))
                else:
                    messages.success(
                        request,
                        f"{vigile.display_name} n'est plus en roulement ({vigile.username}). "
                        "Il réapparaît dans Vigiles : vous pouvez le fixer titulaire via Affectations.",
                    )
                    return redirect("webadmin-roulement")
        elif action == "plan_assignment":
            plan_form = RoulementAssignmentForm(request.POST, actor=request.user)
            if plan_form.is_valid():
                try:
                    created = plan_form.save()
                except ValidationError as exc:
                    messages.error(request, exc.messages[0] if exc.messages else str(exc))
                except IntegrityError:
                    messages.error(
                        request,
                        "Impossible d'enregistrer cette mission (conflit d'affectation). "
                        "Vérifiez que le RLT n'a pas déjà ce créneau, et que le titulaire est bien celui du site.",
                    )
                else:
                    n = len(created)
                    guard = plan_form.cleaned_data["guard"]
                    site = plan_form.cleaned_data["site"]
                    messages.success(
                        request,
                        f"{n} affectation(s) roulement enregistrée(s) pour {guard.display_name} sur « {site.name} ».",
                    )
                    return redirect("webadmin-roulement")
        elif action == "set_cycle_anchor":
            anchor_form = RoulementCycleAnchorForm(request.POST)
            if anchor_form.is_valid():
                guard = anchor_form.save()
                anchor = anchor_form.cleaned_data["cycle_anchor"]
                messages.success(
                    request,
                    f"Cycle 6j/1 repos de {guard.username} redémarré au {anchor:%d/%m/%Y}.",
                )
                return redirect("webadmin-roulement")
    return render(
        request,
        "webadmin/roulement.html",
        {
            "page_title": "Roulement",
            "nav_active": "roulement",
            "roulements": roulements,
            "team_calendars": team_calendars,
            "upcoming_assignments": upcoming_assignments,
            "create_form": create_form,
            "convert_form": convert_form,
            "restore_form": restore_form,
            "plan_form": plan_form,
            "anchor_form": anchor_form,
            "roulement_logs": roulement_logs,
            "today": today,
        },
    )


@admin_web_required
@require_POST
def cancel_roulement_assignment_view(request, pk):
    assignment = get_object_or_404(
        ShiftAssignment.objects.select_related("guard", "site"),
        pk=pk,
        status=ShiftAssignment.Status.ROULEMENT,
    )
    next_url = (request.POST.get("next") or "").strip() or reverse("webadmin-roulement")
    if Checkin.objects.filter(assignment=assignment).exists():
        messages.error(
            request,
            "Impossible d'annuler : des pointages existent déjà sur cette affectation.",
        )
        return redirect(next_url)
    label = f"{assignment.guard.username} @ {assignment.site.name} ({assignment.shift_date:%d/%m/%Y})"
    from reports.roulement_changes import log_roulement_cancelled
    from shifts.roulement_relief import restore_titular_after_roulement_cancel

    log_roulement_cancelled(assignment=assignment, actor=request.user)
    restore_titular_after_roulement_cancel(assignment)
    assignment.delete()
    messages.success(request, f"Affectation roulement supprimée : {label}.")
    return redirect(next_url)


@admin_web_required
def vigile_cv_pdf_view(request, pk):
    vigile = get_object_or_404(User.objects.filter(role=User.Role.VIGILE), pk=pk)
    try:
        from webadmin.vigile_cv_pdf import build_vigile_cv_pdf

        pdf_bytes = build_vigile_cv_pdf(vigile)
    except ImportError:
        messages.error(
            request,
            "La génération PDF n'est pas disponible (dépendance manquante : reportlab).",
        )
        redir = reverse("webadmin-vigile-detail", args=[pk])
        return redirect(redir)
    except Exception:
        _logger.exception("Erreur génération CV PDF vigile %s", pk)
        messages.error(request, "Impossible de générer le CV PDF. Réessayez ou contactez le support.")
        return redirect(reverse("webadmin-vigile-detail", args=[pk]))

    filename_slug = slugify(vigile.get_full_name() or vigile.username) or vigile.username
    filename = f"cv-vigile-{filename_slug}.pdf"
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@admin_web_required
def vigile_delete_view(request, pk):
    vigile = get_object_or_404(User.objects.filter(role=User.Role.VIGILE), pk=pk)
    list_qs = request.GET.urlencode()
    from webadmin.vigile_delete import delete_vigile, get_vigile_delete_context

    delete_ctx = get_vigile_delete_context(vigile)

    if request.method == "POST":
        if not delete_ctx["can_delete"]:
            if request.POST.get("force_release") == "1":
                try:
                    label = vigile.display_name
                    delete_vigile(vigile, actor=request.user, force_release=True)
                except ValueError as exc:
                    messages.error(request, str(exc))
                    redir = reverse("webadmin-vigile-delete", args=[pk])
                    if list_qs:
                        redir = f"{redir}?{list_qs}"
                    return redirect(redir)
                messages.success(
                    request,
                    f"Le vigile {label} a été libéré de ses postes puis supprimé définitivement.",
                )
                redir = reverse("webadmin-vigiles")
                if list_qs:
                    redir = f"{redir}?{list_qs}"
                return redirect(redir)
            messages.error(request, delete_ctx["blockers"][0])
            redir = reverse("webadmin-vigile-delete", args=[pk])
            if list_qs:
                redir = f"{redir}?{list_qs}"
            return redirect(redir)
        try:
            label = vigile.display_name
            delete_vigile(vigile)
        except ValueError as exc:
            messages.error(request, str(exc))
            redir = reverse("webadmin-vigile-delete", args=[pk])
            if list_qs:
                redir = f"{redir}?{list_qs}"
            return redirect(redir)
        messages.success(request, f"Le vigile {label} a été supprimé définitivement.")
        redir = reverse("webadmin-vigiles")
        if list_qs:
            redir = f"{redir}?{list_qs}"
        return redirect(redir)

    return render(
        request,
        "webadmin/vigile_confirm_delete.html",
        {
            "page_title": "Supprimer un vigile",
            "nav_active": "vigiles",
            "vigile": vigile,
            "delete_ctx": delete_ctx,
            "vigiles_list_querystring": list_qs,
        },
    )


@admin_web_required
def affectations_list_view(request):
    today = timezone.localdate()
    horizon_days = 31
    ensure_assignments_for_horizon(days_ahead=horizon_days)

    site_raw = (request.GET.get("site") or "").strip()
    filter_site_pk = int(site_raw) if site_raw.isdigit() else None

    qs = ShiftAssignment.objects.select_related("site", "guard", "original_guard").order_by(
        "-shift_date", "start_time"
    )
    filter_site = None
    if filter_site_pk:
        qs = qs.filter(site_id=filter_site_pk)
        filter_site = Site.objects.filter(pk=filter_site_pk).first()
    include_busy = (request.GET.get("include_busy") or "").strip() in ("1", "true", "yes")
    form = ShiftAssignmentForm(for_create=True)
    shift_type_raw = (request.GET.get("shift_type") or "").strip().lower()
    form_initial: dict = {}
    if filter_site_pk:
        form_initial["site"] = filter_site_pk
    if shift_type_raw in (ShiftAssignmentForm.SHIFT_TYPE_DAY, ShiftAssignmentForm.SHIFT_TYPE_NIGHT):
        form_initial["shift_type"] = shift_type_raw
    if form_initial:
        form = ShiftAssignmentForm(for_create=True, initial=form_initial)
    if filter_site_pk:
        form.fields["site"].queryset = Site.objects.filter(
            Q(is_active=True) | Q(pk=filter_site_pk)
        ).order_by("name")
    dispatch_form = DispatchForm(
        assignments_qs=ShiftAssignment.objects.select_related("site", "guard", "original_guard")
        .filter(shift_date=today)
        .order_by("site__name", "start_time"),
        include_busy=include_busy,
    )
    dispatch_prefill = None
    dispatch_next = reverse("webadmin-affectations")
    next_raw = (request.GET.get("next") or "").strip()
    allowed_next = {reverse("webadmin-affectations"), reverse("webadmin-alertes")}
    if next_raw in allowed_next:
        dispatch_next = next_raw
    dispatch_raw = (request.GET.get("dispatch_assignment") or "").strip()
    if dispatch_raw.isdigit():
        aid = int(dispatch_raw)
        prefill = (
            ShiftAssignment.objects.select_related("site", "guard", "original_guard")
            .filter(pk=aid, shift_date=today)
            .first()
        )
        if prefill is not None:
            dispatch_prefill = prefill
            dispatch_form = DispatchForm(
                assignments_qs=ShiftAssignment.objects.select_related(
                    "site", "guard", "original_guard"
                )
                .filter(shift_date=today)
                .order_by("site__name", "start_time"),
                initial={"assignment": prefill.pk},
                filter_assignment=prefill,
                include_busy=include_busy,
            )
    if request.method == "POST":
        form = ShiftAssignmentForm(request.POST, for_create=True)
        if filter_site_pk:
            form.fields["site"].queryset = Site.objects.filter(
                Q(is_active=True) | Q(pk=filter_site_pk)
            ).order_by("name")
        if form.is_valid():
            try:
                form.save()
                ensure_assignments_for_horizon(days_ahead=horizon_days, force=True)
            except ValidationError as exc:
                _add_validation_errors_to_form(form, exc)
            except IntegrityError:
                _logger.exception("Affectation en doublon (site=%s)", filter_site_pk)
                form.add_error(
                    None,
                    "Cette affectation existe déjà (même vigile, site, date et créneau). "
                    "Vérifiez les titulaires déjà planifiés ou choisissez une autre date.",
                )
            except Exception:
                _logger.exception("Erreur création affectation (site=%s)", filter_site_pk)
                form.add_error(
                    None,
                    "Erreur technique lors de l'enregistrement. Contactez le support si le problème persiste.",
                )
            else:
                mode = form.cleaned_data.get("planning_mode", ShiftAssignmentForm.MODE_PLANIFIER)
                if mode == ShiftAssignmentForm.MODE_EXTRA:
                    days = form.cleaned_data.get("extra_days", 1)
                    messages.success(
                        request,
                        f"Renfort Extra planifié sur {days} jour(s) consécutif(s).",
                    )
                else:
                    messages.success(
                        request,
                        (
                            "Affectation planifiée comme poste titulaire "
                            "(reconduction automatique active)."
                        ),
                    )
                return redirect("webadmin-affectations")
    extras_qs = (
        ShiftAssignment.objects.filter(
            status=ShiftAssignment.Status.EXTRA,
            shift_date__gte=today,
        )
        .select_related("site", "guard")
        .order_by("site__name", "shift_date", "start_time")
    )
    if filter_site_pk:
        extras_qs = extras_qs.filter(site_id=filter_site_pk)

    extras_by_site: dict = {}
    for ex in extras_qs:
        key = (ex.site_id, ex.guard_id, ex.start_time)
        if key not in extras_by_site:
            extras_by_site[key] = {
                "site": ex.site,
                "guard": ex.guard,
                "start_time": ex.start_time,
                "end_time": ex.end_time,
                "first_date": ex.shift_date,
                "last_date": ex.shift_date,
                "count": 1,
            }
        else:
            extras_by_site[key]["last_date"] = ex.shift_date
            extras_by_site[key]["count"] += 1
    extras_summary = sorted(extras_by_site.values(), key=lambda r: (r["site"].name, r["first_date"]))

    return render(
        request,
        "webadmin/affectations.html",
        {
            "page_title": "Affectations",
            "nav_active": "affectations",
            "assignments": qs[:200],
            "form": form,
            "dispatch_form": dispatch_form,
            "dispatch_prefill": dispatch_prefill,
            "dispatch_next": dispatch_next,
            "today": today,
            "filter_site": filter_site,
            "filter_site_pk": filter_site_pk,
            "extras_summary": extras_summary,
            "dispatch_include_busy": include_busy,
        },
    )


@admin_web_required
def affectations_titulaires_view(request):
    today = timezone.localdate()
    horizon_days = 31
    ensure_assignments_for_horizon(days_ahead=horizon_days)
    sites = list(Site.objects.filter(is_active=True).order_by("name"))
    fixed_posts = (
        FixedPost.objects.select_related(
            "site",
            "titular_guard",
            "replacement_guard",
            "suspended_titular_guard",
        )
        .filter(is_active=True, site__in=sites)
        .order_by("site__name", "shift_type")
    )
    fixed_by_site_shift: dict[tuple[int, str], list[FixedPost]] = defaultdict(list)
    for fp in fixed_posts:
        fixed_by_site_shift[(fp.site_id, fp.shift_type)].append(fp)
    today_assignments = (
        ShiftAssignment.objects.select_related("guard")
        .filter(shift_date=today, site__in=sites)
        .order_by("site__name", "start_time")
    )
    today_by_site_shift: dict[tuple[int, str], list[ShiftAssignment]] = defaultdict(list)
    for assignment in today_assignments:
        shift_type = shift_type_for_start_time(assignment.site, assignment.start_time) or "day"
        today_by_site_shift[(assignment.site_id, shift_type)].append(assignment)

    rows = []
    for site in sites:
        day_fixed = fixed_by_site_shift.get((site.id, FixedPost.ShiftType.DAY), [])
        night_fixed = fixed_by_site_shift.get((site.id, FixedPost.ShiftType.NIGHT), [])
        day_today = today_by_site_shift.get((site.id, "day"), [])
        night_today = today_by_site_shift.get((site.id, "night"), [])
        rows.append(
            {
                "site": site,
                "day_fixed_list": day_fixed,
                "night_fixed_list": night_fixed,
                "day_today_list": day_today,
                "night_today_list": night_today,
            }
        )

    return render(
        request,
        "webadmin/affectations_titulaires.html",
        {
            "page_title": "Titulaires par site",
            "nav_active": "affectations",
            "rows": rows,
            "today": today,
        },
    )


@admin_web_required
def affectation_edit_view(request, pk):
    obj = get_object_or_404(ShiftAssignment, pk=pk)
    if request.method == "POST":
        form = ShiftAssignmentForm(request.POST, instance=obj, for_create=False)
        if form.is_valid():
            form.save()
            messages.success(request, "Affectation mise à jour.")
            return redirect("webadmin-affectations")
    else:
        form = ShiftAssignmentForm(instance=obj, for_create=False)
    return render(
        request,
        "webadmin/affectation_form.html",
        {
            "page_title": "Modifier une affectation",
            "nav_active": "affectations",
            "form": form,
            "assignment": obj,
        },
    )


@admin_web_required
def affectation_delete_view(request, pk):
    obj = get_object_or_404(ShiftAssignment, pk=pk)
    if request.method == "POST":
        if Checkin.objects.filter(assignment=obj).exists():
            messages.error(
                request,
                "Impossible de supprimer cette affectation : des pointages y sont déjà enregistrés.",
            )
            return redirect("webadmin-affectations")
        obj.delete()
        messages.success(request, "Affectation supprimée.")
        return redirect("webadmin-affectations")
    return render(
        request,
        "webadmin/affectation_confirm_delete.html",
        {
            "page_title": "Supprimer une affectation",
            "nav_active": "affectations",
            "assignment": obj,
        },
    )


@admin_web_required
@require_POST
def cancel_extra_reinforcement_view(request):
    """Retire les jours Extra restants (sans prise de service) pour un vigile sur un créneau."""
    site_raw = (request.POST.get("site_id") or "").strip()
    guard_raw = (request.POST.get("guard_id") or "").strip()
    start_raw = (request.POST.get("start_time") or "").strip()
    next_url = (request.POST.get("next") or "").strip()
    redirect_to = reverse("webadmin-affectations")
    if next_url.startswith("/dashboard/") and "://" not in next_url:
        redirect_to = next_url

    if not site_raw.isdigit() or not guard_raw.isdigit() or not start_raw:
        messages.error(request, "Paramètres invalides pour retirer le renfort Extra.")
        return redirect(redirect_to)

    try:
        start_time = datetime.strptime(start_raw, "%H:%M:%S").time()
    except ValueError:
        try:
            start_time = datetime.strptime(start_raw, "%H:%M").time()
        except ValueError:
            messages.error(request, "Heure de créneau invalide.")
            return redirect(redirect_to)

    site_id = int(site_raw)
    guard_id = int(guard_raw)
    site = Site.objects.filter(pk=site_id).first()
    guard = User.objects.filter(pk=guard_id, role=User.Role.VIGILE).first()
    if not site or not guard:
        messages.error(request, "Site ou vigile introuvable.")
        return redirect(redirect_to)

    from_date = None
    from_raw = (request.POST.get("from_date") or "").strip()
    if from_raw:
        try:
            from_date = datetime.strptime(from_raw, "%Y-%m-%d").date()
        except ValueError:
            messages.error(request, "Date de début invalide.")
            return redirect(redirect_to)

    try:
        result = cancel_extra_reinforcement(
            site_id=site_id,
            guard_id=guard_id,
            start_time=start_time,
            from_date=from_date,
        )
    except ExtraCancelError as exc:
        messages.error(request, str(exc))
        return redirect(redirect_to)

    msg = (
        f"Renfort Extra retiré pour {guard.display_name} sur « {site.name} » : "
        f"{result['deleted']} jour(s) supprimé(s)."
    )
    if result["skipped_in_service"]:
        msg += (
            f" {result['skipped_in_service']} jour(s) conservé(s) "
            f"(prise de service déjà enregistrée)."
        )
    messages.success(request, msg)
    if redirect_to == reverse("webadmin-affectations"):
        return redirect(f"{redirect_to}?site={site_id}")
    return redirect(redirect_to)


@admin_web_required
def critical_alerts_status_view(request):
    """JSON léger pour le bandeau / son d'alerte sur toutes les pages du dashboard."""
    summary = get_live_critical_alert_counts()
    return JsonResponse(
        {
            "critical_count": summary["critical_count"],
            "alerts_open_count": summary["alerts_open_count"],
            "replacement_needed_count": summary["replacement_needed_count"],
        }
    )


@admin_web_required
def alertes_view(request):
    day_raw = (request.GET.get("date") or "").strip()
    status_filter = (request.GET.get("status") or "day").strip().lower()
    if day_raw:
        try:
            filter_day = datetime.strptime(day_raw, "%Y-%m-%d").date()
        except ValueError:
            filter_day = timezone.localdate()
    else:
        filter_day = timezone.localdate()

    if status_filter == "open":
        day_alerts_qs = LateAlert.objects.filter(status=LateAlert.Status.OPEN)
        filter_day_label = None
    elif status_filter == "acknowledged":
        day_alerts_qs = LateAlert.objects.filter(
            status=LateAlert.Status.ACKNOWLEDGED,
            triggered_at__date=filter_day,
        )
        filter_day_label = filter_day
    else:
        status_filter = "day"
        day_alerts_qs = LateAlert.objects.filter(triggered_at__date=filter_day)
        filter_day_label = filter_day

    summary = get_live_critical_alert_summary(timezone.localdate())
    alerts = (
        day_alerts_qs.select_related(
            "assignment", "assignment__site", "assignment__guard", "admin_recipient"
        )
        .order_by("-triggered_at")[:500]
    )
    replacement_done = list(
        ShiftAssignment.objects.select_related("site", "guard", "original_guard")
        .filter(
            shift_date=filter_day if status_filter != "open" else timezone.localdate(),
            status=ShiftAssignment.Status.REPLACED,
        )
        .order_by("site__name", "start_time")
    )
    alertes_page_qs = urlencode({"date": filter_day.isoformat(), "status": status_filter})
    alertes_page_next = f"{reverse('webadmin-alertes')}?{alertes_page_qs}"

    return render(
        request,
        "webadmin/alertes.html",
        {
            "page_title": "Alertes",
            "nav_active": "alertes",
            "alerts": alerts,
            "filter_day": filter_day,
            "filter_day_label": filter_day_label,
            "status_filter": status_filter,
            "alerts_open_count": summary["alerts_open_count"],
            "alerts_open_all_count": LateAlert.objects.filter(
                status=LateAlert.Status.OPEN
            ).count(),
            "replacement_done": replacement_done,
            "replacement_needed": summary["replacement_needed"],
            "alertes_ack_next": reverse("webadmin-alertes"),
            "alertes_page_next": alertes_page_next,
        },
    )


@admin_web_required
def rapports_view(request):
    qs = _reports_queryset(request)
    site_id = request.GET.get("site")
    report_date = request.GET.get("date")
    month_str = (request.GET.get("month") or "").strip()
    vigile_id = request.GET.get("vigile")
    filter_site_pk = int(site_id) if site_id and str(site_id).isdigit() else None
    filter_vigile_pk = int(vigile_id) if vigile_id and str(vigile_id).isdigit() else None

    bilan = None
    if filter_vigile_pk and month_str:
        try:
            y_str, m_str = month_str.split("-", 1)
            bilan = _vigile_month_bilan(filter_vigile_pk, int(y_str), int(m_str))
        except (ValueError, IndexError):
            bilan = None

    raw_activity = build_activity_events(limit=400, site_id=filter_site_pk)
    activity_rows = [{**e, "occurred_dt": _parse_activity_iso(e.get("occurred_at"))} for e in raw_activity]
    filter_day = None
    filter_month_tuple = None
    if report_date:
        try:
            filter_day = datetime.strptime(report_date, "%Y-%m-%d").date()
        except ValueError:
            filter_day = None
    elif month_str:
        try:
            y_str, m_str = month_str.split("-", 1)
            filter_month_tuple = (int(y_str), int(m_str))
        except (ValueError, IndexError):
            filter_month_tuple = None
    if filter_day is not None:
        activity_rows = [
            row
            for row in activity_rows
            if row.get("occurred_dt") and row["occurred_dt"].date() == filter_day
        ]
    elif filter_month_tuple is not None:
        y, m = filter_month_tuple
        activity_rows = [
            row
            for row in activity_rows
            if row.get("occurred_dt")
            and row["occurred_dt"].year == y
            and row["occurred_dt"].month == m
        ]

    controller_visits = build_controller_visit_report(
        filter_day=filter_day,
        filter_month=filter_month_tuple,
        site_id=filter_site_pk,
    )

    return render(
        request,
        "webadmin/rapports.html",
        {
            "page_title": "Rapports & journal d'activité",
            "nav_active": "rapports",
            "activity_rows": activity_rows,
            "reports": qs[:500],
            "sites": Site.objects.order_by("name"),
            "vigiles": User.objects.filter(role=User.Role.VIGILE)
            .order_by("first_name", "last_name", "username"),
            "filter_site": filter_site_pk,
            "filter_vigile": filter_vigile_pk,
            "filter_date": report_date or "",
            "filter_month": month_str,
            "bilan": bilan,
            "export_querystring": request.GET.urlencode(),
            "controller_visits": controller_visits,
            "can_adjust_attendance": _can_adjust_attendance(request.user),
        },
    )


@admin_web_required
def attendance_report_edit_view(request, pk):
    """Correction manuelle d'un rapport de pointage (jours passés)."""
    if not _can_adjust_attendance(request.user):
        return HttpResponseForbidden(
            "Seuls le super admin et l'admin société peuvent corriger les présences passées."
        )
    report = get_object_or_404(
        AttendanceReport.objects.select_related("site", "guard"),
        pk=pk,
    )
    from reports.admin_attendance import admin_adjust_attendance_report
    from webadmin.forms import AttendanceReportAdjustForm

    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if not next_url.startswith("/dashboard/") or "://" in next_url:
        next_url = reverse("webadmin-rapports")

    initial_decision = (
        AttendanceReportAdjustForm.PRESENCE_ABSENT
        if report.was_absent
        else AttendanceReportAdjustForm.PRESENCE_PRESENT
    )

    if request.method == "POST":
        form = AttendanceReportAdjustForm(request.POST)
        if form.is_valid():
            try:
                admin_adjust_attendance_report(
                    report,
                    presence_decision=form.cleaned_data["presence_decision"],
                    actor=request.user,
                    reason=form.cleaned_data["reason"],
                )
            except ValidationError as exc:
                _add_validation_errors_to_form(form, exc)
            else:
                from webadmin.alert_state import invalidate_alert_summary_cache

                invalidate_alert_summary_cache(report.report_date)
                messages.success(
                    request,
                    f"Pointage corrigé pour {report.guard.display_name} @ {report.site.name} "
                    f"le {report.report_date.strftime('%d/%m/%Y')}.",
                )
                return redirect(next_url)
    else:
        form = AttendanceReportAdjustForm(initial={"presence_decision": initial_decision})

    return render(
        request,
        "webadmin/attendance_report_edit.html",
        {
            "page_title": "Corriger présence / absence",
            "nav_active": "rapports",
            "form": form,
            "report": report,
            "next_url": next_url,
        },
    )


@admin_web_required
def attendance_correction_view(request):
    """Correction rapide depuis la page Rapports (site + vigile + date)."""
    if not _can_adjust_attendance(request.user):
        return HttpResponseForbidden(
            "Seuls le super admin et l'admin société peuvent corriger les présences passées."
        )
    if request.method != "POST":
        return redirect("webadmin-rapports")

    from reports.admin_attendance import admin_adjust_attendance_report
    from webadmin.forms import AttendanceCorrectionLookupForm

    form = AttendanceCorrectionLookupForm(request.POST)
    next_url = (request.POST.get("next") or "").strip()
    if not next_url.startswith("/dashboard/") or "://" in next_url:
        next_url = reverse("webadmin-rapports")

    if not form.is_valid():
        for err in form.non_field_errors():
            messages.error(request, err)
        for field in form:
            for err in field.errors:
                messages.error(request, f"{field.label} : {err}")
        return redirect(next_url)

    site = form.cleaned_data["site"]
    guard = form.cleaned_data["guard"]
    day = form.cleaned_data["report_date"]
    report, _ = AttendanceReport.objects.get_or_create(
        site=site,
        guard=guard,
        report_date=day,
    )
    try:
        admin_adjust_attendance_report(
            report,
            presence_decision=form.cleaned_data["presence_decision"],
            actor=request.user,
            reason=form.cleaned_data["reason"],
        )
    except ValidationError as exc:
        messages.error(request, exc.messages[0] if exc.messages else str(exc))
        return redirect(next_url)

    from webadmin.alert_state import invalidate_alert_summary_cache

    invalidate_alert_summary_cache(day)
    messages.success(
        request,
        f"Pointage corrigé pour {guard.display_name} @ {site.name} le {day.strftime('%d/%m/%Y')}.",
    )
    return redirect(next_url)


@admin_web_required
def export_reports_csv_view(request):
    qs = _reports_queryset(request)[:10000]
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "id",
            "date_rapport",
            "site",
            "vigile",
            "debut",
            "fin",
            "retard",
            "absent",
            "notes",
        ]
    )
    for r in qs:
        writer.writerow(
            [
                r.id,
                r.report_date.isoformat(),
                r.site.name,
                r.guard.get_username(),
                r.started_at.isoformat() if r.started_at else "",
                r.ended_at.isoformat() if r.ended_at else "",
                "oui" if r.was_late else "non",
                "oui" if r.was_absent else "non",
                (r.notes or "").replace("\n", " ").replace("\r", " ")[:500],
            ]
        )
    response = HttpResponse("\ufeff" + buffer.getvalue(), content_type="text/csv; charset=utf-8")
    fname = timezone.now().strftime("rapports_%Y%m%d_%H%M.csv")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


@admin_web_required
def export_controller_visits_csv_view(request):
    """Export CSV détaillé : contrôleur, site, date, heure, score."""
    from reports.controller_visits import query_controller_visit_history

    site_id = request.GET.get("site")
    report_date = request.GET.get("date")
    month_str = (request.GET.get("month") or "").strip()
    filter_site_pk = int(site_id) if site_id and str(site_id).isdigit() else None
    filter_day = None
    filter_month_tuple = None
    if report_date:
        try:
            filter_day = datetime.strptime(report_date, "%Y-%m-%d").date()
        except ValueError:
            filter_day = None
    elif month_str:
        try:
            y_str, m_str = month_str.split("-", 1)
            filter_month_tuple = (int(y_str), int(m_str))
        except (ValueError, IndexError):
            filter_month_tuple = None

    visits = query_controller_visit_history(
        filter_day=filter_day,
        filter_month=filter_month_tuple if filter_day is None else None,
        site_id=filter_site_pk,
        limit=20000,
    )
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "id",
            "date",
            "heure",
            "controleur",
            "controleur_username",
            "site",
            "score_visage",
            "appareil",
        ]
    )
    for visit in visits:
        local_dt = timezone.localtime(visit.visited_at) if visit.visited_at else None
        writer.writerow(
            [
                visit.id,
                local_dt.strftime("%Y-%m-%d") if local_dt else "",
                local_dt.strftime("%H:%M:%S") if local_dt else "",
                visit.controller.display_name,
                visit.controller.username,
                visit.site.name,
                f"{visit.face_score:.4f}" if visit.face_score is not None else "",
                visit.device_id or "",
            ]
        )
    response = HttpResponse("\ufeff" + buffer.getvalue(), content_type="text/csv; charset=utf-8")
    fname = timezone.now().strftime("passages_controleurs_%Y%m%d_%H%M.csv")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


@admin_web_required
def pointages_view(request):
    month_raw = (request.GET.get("month") or "").strip()
    guard_raw = (request.GET.get("guard") or "").strip()
    search_q = (request.GET.get("q") or "").strip()
    page_raw = (request.GET.get("page") or "1").strip()
    today = timezone.localdate()
    if month_raw:
        try:
            month_start = datetime.strptime(f"{month_raw}-01", "%Y-%m-%d").date()
        except ValueError:
            month_start = date(today.year, today.month, 1)
    else:
        month_start = date(today.year, today.month, 1)
    days_in_month = calendar.monthrange(month_start.year, month_start.month)[1]
    month_end = date(month_start.year, month_start.month, days_in_month)

    vigiles_qs = User.objects.filter(role=User.Role.VIGILE).order_by(
        "first_name", "last_name", "username"
    )
    if search_q:
        vigiles_qs = vigiles_qs.filter(
            Q(username__icontains=search_q)
            | Q(first_name__icontains=search_q)
            | Q(last_name__icontains=search_q)
            | Q(email__icontains=search_q)
            | Q(phone_number__icontains=search_q)
        )
    vigiles_by_id = {u.id: u for u in vigiles_qs}
    scheduled_days_by_guard = defaultdict(set)
    site_counts_by_guard = defaultdict(lambda: defaultdict(int))

    month_assignments = ShiftAssignment.objects.select_related(
        "guard", "site", "original_guard"
    ).filter(shift_date__range=(month_start, month_end))
    for assignment in month_assignments:
        titular_id = assignment.original_guard_id or assignment.guard_id
        scheduled_days_by_guard[titular_id].add(assignment.shift_date)
        site_counts_by_guard[titular_id][assignment.site.name] += 1

    present_days_by_guard = defaultdict(set)
    month_reports = AttendanceReport.objects.filter(
        report_date__range=(month_start, month_end),
        started_at__isnull=False,
        ended_at__isnull=False,
        was_absent=False,
    ).only("guard_id", "report_date")
    for report in month_reports:
        present_days_by_guard[report.guard_id].add(report.report_date)

    month_reports_by_guard_date: dict[tuple[int, date], AttendanceReport] = {}
    for report in AttendanceReport.objects.filter(
        report_date__range=(month_start, month_end),
    ).only("guard_id", "report_date", "started_at", "ended_at", "was_absent"):
        month_reports_by_guard_date[(report.guard_id, report.report_date)] = report

    paginator = Paginator(vigiles_qs, 24)
    page_obj = paginator.get_page(page_raw)
    summary_rows = []
    for guard in page_obj.object_list:
        scheduled_days = scheduled_days_by_guard.get(guard.id, set())
        present_days = present_days_by_guard.get(guard.id, set())
        scheduled_past_or_today = {d for d in scheduled_days if d <= today}
        absent_days = scheduled_past_or_today - present_days
        site_counts = site_counts_by_guard.get(guard.id, {})
        titular_site = max(site_counts, key=site_counts.get) if site_counts else "—"
        summary_rows.append(
            {
                "guard": guard,
                "titular_site": titular_site,
                "scheduled_count": len(scheduled_days),
                "scheduled_future_count": len(scheduled_days) - len(scheduled_past_or_today),
                "present_count": len(present_days),
                "absent_count": len(absent_days),
            }
        )

    selected_guard = None
    selected_calendar_days = []
    if guard_raw.isdigit():
        selected_guard = vigiles_by_id.get(int(guard_raw))
    if selected_guard:
        scheduled_days = scheduled_days_by_guard.get(selected_guard.id, set())
        present_days = present_days_by_guard.get(selected_guard.id, set())
        for day in range(1, days_in_month + 1):
            d = date(month_start.year, month_start.month, day)
            report = month_reports_by_guard_date.get((selected_guard.id, d))
            if d in present_days:
                status = "present"
            elif (
                report
                and report.started_at
                and not report.ended_at
                and d < today
            ):
                status = "incomplete"
            elif report and report.was_absent:
                status = "absent"
            elif (
                d == today
                and d in scheduled_days
                and report
                and report.started_at
                and not report.ended_at
            ):
                status = "in_progress"
            elif d > today and d in scheduled_days:
                status = "planned"
            elif d in scheduled_days:
                status = "absent"
            else:
                status = "off"
            selected_calendar_days.append({"date": d, "status": status})

    recent_checkins = collect_recent_checkins(limit=500)

    return render(
        request,
        "webadmin/pointages.html",
        {
            "page_title": "Pointages",
            "nav_active": "pointages",
            "month_start": month_start,
            "month_value": month_start.strftime("%Y-%m"),
            "days_in_month": days_in_month,
            "summary_rows": summary_rows,
            "selected_guard": selected_guard,
            "selected_calendar_days": selected_calendar_days,
            "search_q": search_q,
            "page_obj": page_obj,
            "total_vigiles": paginator.count,
            "recent_checkins": recent_checkins,
        },
    )


@admin_web_required
def open_shifts_view(request):
    """Postes avec prise de service pointée mais fin non clôturée (dont veille / jours précédents)."""
    today = timezone.localdate()
    site_raw = (request.GET.get("site") or "").strip()
    stale_only = request.GET.get("stale") == "1"
    site_id = int(site_raw) if site_raw.isdigit() else None

    from webadmin.open_shifts import collect_open_shift_rows

    rows = collect_open_shift_rows(today=today, site_id=site_id, stale_only=stale_only)
    stale_count = sum(1 for row in rows if row.is_stale)
    sites = Site.objects.filter(is_active=True).order_by("name")

    return render(
        request,
        "webadmin/open_shifts.html",
        {
            "page_title": "Services ouverts",
            "nav_active": "open_shifts",
            "today": today,
            "rows": rows,
            "stale_count": stale_count,
            "total_count": len(rows),
            "sites": sites,
            "filter_site_id": site_id,
            "filter_stale_only": stale_only,
        },
    )


@admin_web_required
def supervisor_force_end_view(request, pk: int):
    """Clôture superviseur : fin de service sans relève ni app vigile."""
    next_url = (request.POST.get("next") or "").strip() or reverse("webadmin-open-shifts")
    if request.method != "POST":
        return redirect(next_url)

    assignment = get_object_or_404(
        ShiftAssignment.objects.select_related("site", "guard"),
        pk=pk,
    )
    reason = (request.POST.get("reason") or "").strip()
    from webadmin.admin_force_end import ForceEndError, supervisor_force_end_assignment

    try:
        supervisor_force_end_assignment(assignment, actor=request.user, reason=reason)
    except ForceEndError as exc:
        messages.error(request, str(exc))
        return redirect(next_url)

    messages.success(
        request,
        f"Fin de service enregistrée pour {assignment.guard.display_name} "
        f"@ {assignment.site.name} (affectation n°{assignment.id}).",
    )
    return redirect(next_url)


@admin_web_required
def export_pointages_csv_view(request):
    raw_qs = _checkins_queryset(request)[:15000]
    qs = []
    seen_start_end = set()
    for c in raw_qs:
        if c.type in [Checkin.Type.START, Checkin.Type.END]:
            key = (c.assignment_id, c.type)
            if key in seen_start_end:
                continue
            seen_start_end.add(key)
        qs.append(c)
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "id",
            "horodatage",
            "type",
            "vigile",
            "site",
            "affectation_id",
            "dans_geofence",
            "distance_site_m",
            "latitude",
            "longitude",
        ]
    )
    for c in qs:
        writer.writerow(
            [
                c.id,
                c.timestamp.isoformat(),
                c.type,
                c.guard.get_username(),
                c.assignment.site.name,
                c.assignment_id,
                "oui" if c.within_geofence else "non",
                "" if c.distance_from_site_meters is None else round(c.distance_from_site_meters, 1),
                str(c.latitude),
                str(c.longitude),
            ]
        )
    response = HttpResponse("\ufeff" + buffer.getvalue(), content_type="text/csv; charset=utf-8")
    fname = timezone.now().strftime("pointages_%Y%m%d_%H%M.csv")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


@admin_web_required
@require_POST
def system_refresh_view(request):
    """Actualisation serveur : caches, planifications orphelines, horizon titulaires."""
    from webadmin.system_refresh import refresh_operational_state

    result = refresh_operational_state()
    next_url = (request.POST.get("next") or "").strip()
    if not next_url.startswith("/dashboard/") or "://" in next_url:
        next_url = reverse("webadmin-dashboard")
    msg = "Données resynchronisées"
    if result["purged_assignments"]:
        msg += f" ({result['purged_assignments']} planification(s) orpheline(s) retirée(s))"
    if result["alerts_scan_queued"]:
        msg += " · scan alertes lancé"
    messages.success(request, msg + ".")
    return redirect(next_url)


@admin_web_required
def ack_alert_view(request, alert_id: int):
    if request.method != "POST":
        return redirect("webadmin-alertes")
    alert = get_object_or_404(LateAlert, id=alert_id)
    from reports.alert_ack import acknowledge_late_alert, normalize_presence_decision, presence_decision_label

    decision = normalize_presence_decision(request.POST.get("presence_decision"))
    acknowledge_late_alert(alert, request.user, presence_decision=decision)
    messages.success(
        request,
        f"Alerte n°{alert.id} acquittée ({presence_decision_label(decision)}) "
        f"par {request.user.get_full_name() or request.user.username}.",
    )
    return redirect(request.POST.get("next") or "webadmin-alertes")


@admin_web_required
def ack_replacement_assignment_view(request, pk: int):
    """Acquitter depuis « Remplacement à prévoir » (avec ou sans alerte ouverte)."""
    if request.method != "POST":
        return redirect("webadmin-alertes")
    assignment = get_object_or_404(
        ShiftAssignment.objects.select_related("site", "guard"),
        pk=pk,
    )
    from reports.alert_ack import (
        acknowledge_assignment_late,
        normalize_presence_decision,
        presence_decision_label,
    )

    decision = normalize_presence_decision(request.POST.get("presence_decision"))
    alert = acknowledge_assignment_late(
        assignment,
        request.user,
        presence_decision=decision,
    )
    messages.success(
        request,
        f"Retard acquitté pour {assignment.guard.display_name} @ {assignment.site.name} "
        f"({presence_decision_label(decision)}, alerte n°{alert.id}).",
    )
    return redirect(request.POST.get("next") or "webadmin-alertes")


@admin_web_required
def reinstate_titular_view(request, fixed_post_id: int):
    """Réintègre le titulaire suspendu (superviseur / admin)."""
    post = get_object_or_404(
        FixedPost.objects.select_related(
            "site", "titular_guard", "suspended_titular_guard"
        ),
        pk=fixed_post_id,
        is_active=True,
    )
    next_url = (request.POST.get("next") or "").strip() or reverse(
        "webadmin-affectations-titulaires"
    )
    if request.method != "POST":
        return redirect(next_url)
    reason = (request.POST.get("reason") or "").strip()
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.db import IntegrityError
    from shifts.titular_replacement import reinstate_suspended_titular

    try:
        reinstate_suspended_titular(post, reason=reason, actor=request.user)
    except DjangoValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect(next_url)
    except IntegrityError:
        messages.error(
            request,
            "Réintégration impossible : conflit de planning ou de poste. "
            "Contactez le support ou libérez le titulaire suspendu sans réintégration.",
        )
        return redirect(next_url)

    name = post.titular_guard.display_name
    site = post.site.name
    messages.success(
        request,
        f"{name} a été repositionné comme titulaire sur « {site} » ({post.get_shift_type_display()}).",
    )
    return redirect(next_url)


@admin_web_required
def retire_titular_view(request, fixed_post_id: int):
    """Retire un titulaire du poste fixe (réduction d'effectif, mutation, etc.)."""
    post = get_object_or_404(
        FixedPost.objects.select_related("site", "titular_guard"),
        pk=fixed_post_id,
        is_active=True,
    )
    next_url = (request.POST.get("next") or "").strip() or reverse(
        "webadmin-affectations-titulaires"
    )
    if request.method != "POST":
        return redirect(next_url)
    reason = (request.POST.get("reason") or "").strip()
    clear_suspended = request.POST.get("clear_suspended") == "1"
    from django.core.exceptions import ValidationError as DjangoValidationError
    from shifts.titular_replacement import retire_titular_fixed_post

    try:
        _, cancelled, closed = retire_titular_fixed_post(
            post,
            reason=reason,
            actor=request.user,
            clear_suspended=clear_suspended,
        )
    except DjangoValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect(next_url)

    name = post.titular_guard.display_name
    site = post.site.name
    shift = post.get_shift_type_display()
    parts = []
    if closed:
        parts.append(f"{closed} service(s) en cours clôturé(s)")
    if cancelled:
        parts.append(f"{cancelled} affectation(s) planifiée(s) annulée(s)")
    detail = f" ({', '.join(parts)})." if parts else ""
    messages.success(
        request,
        f"{name} a été retiré du poste {shift.lower()} sur « {site} ».{detail}",
    )
    return redirect(next_url)


@admin_web_required
def dismiss_suspended_titular_view(request, fixed_post_id: int):
    """Libère le titulaire suspendu sans réintégration (le titulaire actuel reste)."""
    post = get_object_or_404(
        FixedPost.objects.select_related("site", "titular_guard", "suspended_titular_guard"),
        pk=fixed_post_id,
        is_active=True,
    )
    next_url = (request.POST.get("next") or "").strip() or reverse(
        "webadmin-affectations-titulaires"
    )
    if request.method != "POST":
        return redirect(next_url)
    reason = (request.POST.get("reason") or "").strip()
    from django.core.exceptions import ValidationError as DjangoValidationError
    from shifts.titular_replacement import dismiss_suspended_titular

    try:
        suspended_name = (
            post.suspended_titular_guard.display_name
            if post.suspended_titular_guard_id
            else "Titulaire suspendu"
        )
        titular_name = post.titular_guard.display_name
        dismiss_suspended_titular(post, reason=reason, actor=request.user)
    except DjangoValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect(next_url)

    messages.success(
        request,
        f"{suspended_name} a été libéré (sans réintégration) sur « {post.site.name} ». "
        f"{titular_name} reste titulaire actuel.",
    )
    return redirect(next_url)


@admin_web_required
def dispatch_view(request):
    if request.method != "POST":
        return redirect("webadmin-affectations")
    today = timezone.localdate()
    form = DispatchForm(
        request.POST,
        assignments_qs=ShiftAssignment.objects.filter(shift_date=today).select_related(
            "site", "guard", "original_guard"
        ),
    )
    if not form.is_valid():
        for err in form.errors.values():
            for e in err:
                messages.error(request, e)
        return redirect(request.POST.get("next") or "webadmin-affectations")

    assignment = form.cleaned_data["assignment"]
    replacement = form.cleaned_data["replacement_guard"]
    if assignment.shift_date != today:
        messages.error(request, "Seules les affectations du jour peuvent être modifiées par dépêche.")
        return redirect(request.POST.get("next") or "webadmin-affectations")
    if replacement.pk == assignment.guard_id:
        messages.error(request, "Choisissez un autre vigile que celui déjà affecté.")
        return redirect(request.POST.get("next") or "webadmin-affectations")

    from alerts.services import notify_dispatch_replacement
    from django.core.exceptions import ValidationError as DjangoValidationError
    from shifts.dispatch import dispatch_replacement_message, process_dispatch_replacement

    previous_name = assignment.guard.display_name
    absent_guard_id = assignment.guard_id
    update_fields = ["guard", "status"]
    if assignment.original_guard_id is None:
        assignment.original_guard_id = assignment.guard_id
        update_fields.append("original_guard_id")
    assignment.guard = replacement
    assignment.status = ShiftAssignment.Status.REPLACED
    assignment.updated_at = timezone.now()
    update_fields.append("updated_at")
    assignment.save(update_fields=update_fields)

    promoted_post = None
    try:
        promoted_post = process_dispatch_replacement(
            assignment,
            absent_guard_id=absent_guard_id,
            replacement_guard_id=replacement.pk,
            actor=request.user,
        )
    except DjangoValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect(request.POST.get("next") or "webadmin-affectations")

    notify_dispatch_replacement(assignment, previous_name)
    msg = dispatch_replacement_message(
        assignment,
        previous_name=previous_name,
        replacement_name=replacement.display_name,
        promoted_post=promoted_post,
    )
    messages.success(request, msg.replace("**", ""))
    return redirect(request.POST.get("next") or "webadmin-affectations")
