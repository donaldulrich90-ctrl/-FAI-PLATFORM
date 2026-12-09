from __future__ import annotations

import csv
import io
import json
from datetime import date as date_type
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Min, Q, Sum
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.core.models import NetworkDevice, Site
from apps.tenants.access import user_sees_all_tenants

from .models import PlanAbonnement, Ticket, TicketPlainte, WiFiSimpleSubscriber, WifiTicketBatch
from .router_control import (
    activate_subscriber,
    disconnect_hotspot_session,
    fetch_mikrotik_hotspot_active_details,
    fetch_mikrotik_hotspot_hosts,
    suspend_subscriber,
    update_subscriber_speed,
)
from .services.ticket_pdf import generate_tickets_pdf

User = get_user_model()


# ── Helpers de permission ─────────────────────────────────────────────────────

def _ensure_revendeur_or_admin(user) -> None:
    if not (getattr(user, "is_revendeur", False) or getattr(user, "is_admin_role", False)):
        raise PermissionDenied


def _ensure_admin_or_tech(user) -> None:
    if not (getattr(user, "is_admin_role", False) or getattr(user, "is_technician", False)):
        raise PermissionDenied


def _tenant_sites(user):
    if user_sees_all_tenants(user):
        return Site.objects.all()
    tid = getattr(user, "tenant_id", None)
    return Site.objects.filter(tenant_id=tid) if tid else Site.objects.none()


def _tenant_mikrotiks(user):
    if user_sees_all_tenants(user):
        return NetworkDevice.objects.filter(vendor=NetworkDevice.Vendor.MIKROTIK, is_active=True)
    tid = getattr(user, "tenant_id", None)
    return (
        NetworkDevice.objects.filter(
            vendor=NetworkDevice.Vendor.MIKROTIK, is_active=True, site__tenant_id=tid
        )
        if tid
        else NetworkDevice.objects.none()
    )


# ── 1. CLIENTS CONNECTÉS ─────────────────────────────────────────────────────

@login_required
def clients_list(request: HttpRequest) -> HttpResponse:
    """Tableau temps réel des clients connectés au hotspot."""
    _ensure_admin_or_tech(request.user)

    sites = list(_tenant_sites(request.user).order_by("name"))
    context = {
        "sites": sites,
        "selected_site_id": request.GET.get("site", ""),
    }
    return render(request, "wifi_zone/clients_list.html", context)


@login_required
def clients_api(request: HttpRequest) -> JsonResponse:
    """API JSON : sessions hotspot actives de tous les MikroTik du tenant."""
    _ensure_admin_or_tech(request.user)

    site_filter = request.GET.get("site", "")
    devices = _tenant_mikrotiks(request.user).select_related("site")
    if site_filter:
        devices = devices.filter(site__site_id=site_filter)

    sessions: list[dict] = []
    for device in devices:
        raw_sessions = fetch_mikrotik_hotspot_active_details(device)
        for s in raw_sessions:
            sessions.append({
                "session_id": s.get(".id", ""),
                "user": s.get("user", ""),
                "mac": s.get("mac-address", ""),
                "ip": s.get("address", ""),
                "uptime": s.get("uptime", "—"),
                "bytes_in": _fmt_bytes(s.get("bytes-in")),
                "bytes_out": _fmt_bytes(s.get("bytes-out")),
                "site_name": device.site.name,
                "site_id": device.site.site_id,
                "device_pk": device.pk,
                "device_name": device.name,
            })

    return JsonResponse({"sessions": sessions, "count": len(sessions)})


def _fmt_bytes(raw: str | None) -> str:
    if not raw:
        return "—"
    try:
        b = int(raw)
    except (ValueError, TypeError):
        return raw
    if b < 1024:
        return f"{b} B"
    if b < 1024 ** 2:
        return f"{b / 1024:.1f} KB"
    if b < 1024 ** 3:
        return f"{b / 1024 ** 2:.1f} MB"
    return f"{b / 1024 ** 3:.2f} GB"


@login_required
@require_POST
def client_disconnect(request: HttpRequest) -> JsonResponse:
    """Déconnecte une session hotspot active."""
    _ensure_admin_or_tech(request.user)

    device_pk = request.POST.get("device_pk", "")
    session_id = request.POST.get("session_id", "")
    username = request.POST.get("username", "")

    if not device_pk or not session_id:
        return JsonResponse({"ok": False, "error": "Paramètres manquants."}, status=400)

    devices = _tenant_mikrotiks(request.user)
    device = get_object_or_404(devices, pk=device_pk)

    ok, err = disconnect_hotspot_session(
        device,
        session_id,
        username,
        performed_by=request.user,
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    return JsonResponse({"ok": ok, "error": err})


@login_required
def client_detail(request: HttpRequest, username: str) -> HttpResponse:
    """Détail d'un client : historique tickets et logs audit."""
    _ensure_admin_or_tech(request.user)
    from apps.monitoring.models import RouterAuditLog

    tickets = (
        Ticket.objects.filter(code=username)
        .select_related("site", "sold_by", "batch")
        .order_by("-created_at")
    )
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        tickets = tickets.filter(site__tenant_id=tid) if tid else tickets.none()

    audit_logs = (
        RouterAuditLog.objects.filter(target=username)
        .select_related("device", "performed_by")
        .order_by("-created_at")[:30]
    )

    context = {
        "username": username,
        "tickets": tickets,
        "audit_logs": audit_logs,
    }
    return render(request, "wifi_zone/client_detail.html", context)


# ── 2. REVENDEUR DASHBOARD ────────────────────────────────────────────────────

@login_required
def revendeur_dashboard(request: HttpRequest) -> HttpResponse:
    """Synthèse ventes / commissions pour le revendeur connecté."""
    _ensure_revendeur_or_admin(request.user)

    user = request.user
    # Tickets du revendeur : rattachés par sold_by OU par préfixe de code
    # (codes de la forme "VI3630", préfixe collé sans tiret).
    prefix = (getattr(user, "ticket_prefix", "") or "").strip().upper()
    owner = Q(sold_by=user)
    if prefix:
        owner |= Q(code__startswith=prefix)
    qs = Ticket.objects.filter(owner)
    if not user_sees_all_tenants(user):
        tid = getattr(user, "tenant_id", None)
        qs = qs.filter(site__tenant_id=tid) if tid else qs.none()

    # On ne compte comme "vendus" que les tickets réellement ACTIVÉS par un
    # client (consommés). Les tickets générés mais non utilisés = stock, pas
    # de la recette.
    activated = qs.filter(
        status__in=[Ticket.Status.USED, Ticket.Status.EXPIRED]
    )
    agg = activated.aggregate(
        nb=Count("id"),
        brut=Sum("price_xof"),
        commissions=Sum("commission_amount_xof"),
        net_fai=Sum("net_to_isp_xof"),
    )

    def _d(v) -> Decimal:
        return v if isinstance(v, Decimal) else Decimal(v or 0)

    brut = _d(agg["brut"])
    commissions = _d(agg["commissions"])
    net_fai = _d(agg["net_fai"])
    derniers = activated.select_related("site", "consommation").order_by("-used_at")[:25]

    batches = WifiTicketBatch.objects.filter(created_by=user).select_related("site").order_by("-created_at")[:10]

    # Stock de tickets restants (générés, pas encore vendus ni utilisés)
    dispo = qs.filter(status=Ticket.Status.AVAILABLE, sold_at__isnull=True)
    tickets_restants = dispo.count()
    seuil_stock = int(getattr(settings, "REVENDEUR_STOCK_ALERTE_SEUIL", 10))

    # Détail du stock restant PAR DURÉE (2h, 24h, 5j…)
    _dur_labels = dict(Ticket.Duration.choices)
    _dur_order = ["2h", "3h", "4h", "1d", "5j", "1w", "30j", "illimite"]
    _restants_map = {
        r["duration"]: r["n"]
        for r in dispo.values("duration").annotate(n=Count("id"))
    }
    restants_par_duree = [
        {"code": d, "label": _dur_labels.get(d, d), "n": _restants_map[d]}
        for d in _dur_order
        if _restants_map.get(d)
    ]

    context = {
        "revendeur": user,
        "nb_ventes": agg["nb"] or 0,
        "brut_xof": brut,
        "commissions_xof": commissions,
        "net_a_reverser_xof": net_fai,
        "derniers_tickets": derniers,
        "taux_defaut": user.default_commission_percent if getattr(user, "is_revendeur", False) else Decimal("0"),
        "recent_batches": batches,
        "tickets_restants": tickets_restants,
        "seuil_stock": seuil_stock,
        "stock_bas": tickets_restants <= seuil_stock,
        "restants_par_duree": restants_par_duree,
    }
    return render(request, "wifi_zone/revendeur_dashboard.html", context)


@login_required
def revendeur_point_de_vente(request: HttpRequest) -> HttpResponse:
    """Point de vente revendeur (Option A) : cliquer une durée sort un ticket du stock.

    À la vente, le ticket reçoit `sold_at` (sortie de stock) et son code s'affiche pour
    le donner au client. La recette et l'expiration 24h ne démarrent qu'à la 1re
    connexion WiFi du client (activation), pas à la vente.
    """
    _ensure_revendeur_or_admin(request.user)
    user = request.user

    prefix = (getattr(user, "ticket_prefix", "") or "").strip().upper()
    owner = Q(sold_by=user)
    if prefix:
        owner |= Q(code__startswith=prefix)
    base = Ticket.objects.filter(owner)
    if not user_sees_all_tenants(user):
        tid = getattr(user, "tenant_id", None)
        base = base.filter(site__tenant_id=tid) if tid else base.none()

    dispo = base.filter(status=Ticket.Status.AVAILABLE, sold_at__isnull=True)

    if request.method == "POST":
        # Le formulaire du point de vente envoie le champ "duration_code".
        duration = (
            request.POST.get("duration_code")
            or request.POST.get("duration")
            or ""
        ).strip()
        ticket_id = (
            dispo.filter(duration=duration).order_by("code").values_list("id", flat=True).first()
        )
        if ticket_id is None:
            messages.error(request, "Plus de tickets disponibles pour cette durée.")
            return redirect("wifi_zone:revendeur_point_de_vente")
        # Réservation atomique : un seul vendeur gagne la course sur ce ticket.
        updated = Ticket.objects.filter(
            id=ticket_id, sold_at__isnull=True, status=Ticket.Status.AVAILABLE
        ).update(sold_at=timezone.now(), sold_by=user)
        if not updated:
            messages.warning(request, "Ce ticket vient d'être vendu, réessaie.")
            return redirect("wifi_zone:revendeur_point_de_vente")
        t = Ticket.objects.get(id=ticket_id)
        # Log vente
        try:
            from apps.core.models import ActivityLog
            ActivityLog.log(request, ActivityLog.Action.TICKET_SELL,
                f"Ticket {t.code} vendu ({t.get_duration_display()}, {t.price_xof} XOF)")
        except Exception:
            pass
        request.session["pdv_last"] = {
            "code": t.code,
            "duration": t.get_duration_display(),
            "prix": str(t.price_xof),
        }
        return redirect("wifi_zone:revendeur_point_de_vente")

    # GET — durées disponibles (avec compteur et prix), stock, ventes du jour
    _labels = dict(Ticket.Duration.choices)
    _order = ["2h", "3h", "4h", "1d", "5j", "1w", "30j", "illimite"]
    rows = dispo.values("duration").annotate(n=Count("id"), prix=Min("price_xof"))
    by = {r["duration"]: r for r in rows}
    durations = [
        {"code": d, "label": _labels.get(d, d), "n": by[d]["n"], "prix": by[d]["prix"]}
        for d in _order
        if d in by
    ]

    today = timezone.localdate()
    vendus_aujourdhui = base.filter(sold_at__date=today).count()

    return render(
        request,
        "wifi_zone/point_de_vente.html",
        {
            "durations": durations,
            "stock_total": dispo.count(),
            "vendus_aujourdhui": vendus_aujourdhui,
            "last": request.session.pop("pdv_last", None),
        },
    )


# ── 3. GÉNÉRATION DE TICKETS REVENDEUR ───────────────────────────────────────

@login_required
def revendeur_generate_batch(request: HttpRequest) -> HttpResponse:
    """Formulaire + traitement pour générer un lot de tickets MikroTik.

    Génération réservée à l'ADMIN : il sélectionne le revendeur destinataire
    dans un dropdown, ce qui lui attribue le stock. Les revendeurs ne génèrent
    PAS de tickets ; ils vendent depuis leur stock via le point de vente.
    Un revendeur qui atteint cette URL est refusé.
    """
    user = request.user
    is_admin = getattr(user, "is_admin_role", False)
    is_tech = getattr(user, "is_technician", False)
    is_rev = getattr(user, "is_revendeur", False)

    if not (is_admin or is_tech):
        raise PermissionDenied

    from .services.wifi_access_code import WifiAccessCodeService
    from .router_control import default_hotspot_profile_for_duration

    sites = _tenant_sites(user).order_by("name")

    # Revendeurs disponibles (pour le dropdown admin)
    autonomes = []
    if is_admin:
        qs = User.objects.filter(
            role=User.Role.REVENDEUR,
        )
        if not user_sees_all_tenants(user):
            tid = getattr(user, "tenant_id", None)
            qs = qs.filter(tenant_id=tid) if tid else qs.none()
        autonomes = list(qs.select_related("site").order_by("username"))

    DURATION_CHOICES = [
        ("3h", "3 Heures"),
        ("1d", "24 Heures"),
        ("5j", "5 Jours"),
        ("1w", "7 Jours"),
        ("30j", "30 Jours"),
        ("illimite", "Illimité"),
    ]
    MAX_QUANTITY = 100
    QUANTITY_CHOICES = [5, 10, 20, 50, 100]

    if request.method == "POST":
        # Déterminer le seller
        if is_admin:
            rev_pk = request.POST.get("revendeur_pk", "").strip()
            if not rev_pk:
                messages.error(request, "Veuillez sélectionner un revendeur.")
                return redirect("wifi_zone:revendeur_generate_batch")
            rev_qs = User.objects.filter(
                role=User.Role.REVENDEUR,
            )
            if not user_sees_all_tenants(user):
                tid = getattr(user, "tenant_id", None)
                rev_qs = rev_qs.filter(tenant_id=tid) if tid else rev_qs.none()
            seller = get_object_or_404(rev_qs, pk=rev_pk)
        else:
            seller = user

        site_pk = request.POST.get("site_pk", "")
        duration = request.POST.get("duration", "3h")
        try:
            quantity = int(request.POST.get("quantity", "10"))
        except ValueError:
            quantity = 10
        if quantity > MAX_QUANTITY:
            messages.error(request, f"La quantité maximale est {MAX_QUANTITY} tickets par lot.")
            return redirect("wifi_zone:revendeur_generate_batch")
        try:
            unit_price = Decimal(request.POST.get("unit_price", "0"))
        except Exception:
            unit_price = Decimal("0")
        profile = request.POST.get("profile", "").strip()

        site = get_object_or_404(sites, pk=site_pk)

        if not profile:
            try:
                profile = default_hotspot_profile_for_duration(duration)
            except ValueError:
                profile = "default"

        svc = WifiAccessCodeService()
        try:
            tickets, errors = svc.create_revendeur_batch(
                site=site,
                duration=duration,
                unit_price_xof=unit_price,
                quantity=quantity,
                seller=seller,
                profile=profile,
                push_to_mikrotik=True,
            )
        except ValueError as e:
            messages.error(request, str(e))
            return redirect("wifi_zone:revendeur_generate_batch")

        if errors:
            for err in errors:
                messages.warning(request, err)

        if tickets:
            # Log ticket generation
            try:
                from apps.core.models import ActivityLog
                ActivityLog.log(request, ActivityLog.Action.TICKET_GENERATE,
                    f"{len(tickets)} tickets générés (batch {tickets[0].batch_id})")
            except Exception:
                pass
            request.session[f"batch_print_{tickets[0].batch_id}"] = [t.pk for t in tickets]
            return redirect("wifi_zone:revendeur_print", batch_pk=tickets[0].batch_id)

        messages.error(request, "Aucun ticket généré.")
        return redirect("wifi_zone:revendeur_generate_batch")

    context = {
        "sites": sites,
        "duration_choices": DURATION_CHOICES,
        "quantity_choices": QUANTITY_CHOICES,
        "max_quantity": MAX_QUANTITY,
        "autonomes": autonomes,
        "is_admin": is_admin,
    }
    return render(request, "wifi_zone/revendeur_generate_batch.html", context)


@login_required
def revendeur_print(request: HttpRequest, batch_pk: int) -> HttpResponse:
    """Vue d'impression optimisée pour un lot de tickets revendeur."""
    _ensure_revendeur_or_admin(request.user)
    user = request.user

    batch_qs = WifiTicketBatch.objects.select_related("site")
    if not user_sees_all_tenants(user):
        tid = getattr(user, "tenant_id", None)
        batch_qs = batch_qs.filter(site__tenant_id=tid) if tid else batch_qs.none()
    if getattr(user, "is_revendeur", False) and not getattr(user, "is_admin_role", False):
        batch_qs = batch_qs.filter(created_by=user)

    batch = get_object_or_404(batch_qs, pk=batch_pk)
    ticket_qs = Ticket.objects.filter(batch=batch).select_related("site").order_by("code")
    ticket_list = list(ticket_qs)
    total = len(ticket_list)

    PER_PAGE = 50
    pages = []
    for i in range(0, max(1, total), PER_PAGE):
        chunk = ticket_list[i:i + PER_PAGE]
        unit_price = int(chunk[0].price_xof) if chunk else 0
        pages.append({
            "numbered_tickets": [(i + j + 1, t) for j, t in enumerate(chunk)],
            "count": len(chunk),
            "unit_price": unit_price,
            "total_xof": sum(int(t.price_xof) for t in chunk),
            "first_num": i + 1,
            "last_num": i + len(chunk),
        })

    DURATION_LABELS = {"3h": "3 Heures", "1d": "24 Heures", "5j": "5 Jours", "1w": "7 Jours", "30j": "30 Jours", "illimite": "Illimité"}
    context = {
        "batch": batch,
        "tickets": ticket_list,
        "pages": pages,
        "total": total,
        "duration_label": DURATION_LABELS.get(batch.duration, batch.duration),
        "ssid": batch.site.name,
    }
    return render(request, "wifi_zone/revendeur_print.html", context)


# ── 4. ADMIN REVENDEURS ───────────────────────────────────────────────────────

@login_required
def admin_revendeur_list(request: HttpRequest) -> HttpResponse:
    """Liste des revendeurs avec statistiques (admin uniquement)."""
    if not getattr(request.user, "is_admin_role", False):
        raise PermissionDenied

    tid = None if user_sees_all_tenants(request.user) else getattr(request.user, "tenant_id", None)

    qs = User.objects.filter(role=User.Role.REVENDEUR)
    if tid:
        qs = qs.filter(tenant_id=tid)

    seuil_stock = int(getattr(settings, "REVENDEUR_STOCK_ALERTE_SEUIL", 10))
    _dur_labels = dict(Ticket.Duration.choices)
    _dur_order = ["2h", "3h", "4h", "1d", "5j", "1w", "30j", "illimite"]
    revendeurs = []
    for rev in qs.select_related("site", "tenant"):
        prefix = (getattr(rev, "ticket_prefix", "") or "").strip().upper()
        owner = Q(sold_by=rev)
        if prefix:
            owner |= Q(code__startswith=prefix)
        owned = Ticket.objects.filter(owner)
        if tid:
            owned = owned.filter(site__tenant_id=tid)
        _dispo = owned.filter(status=Ticket.Status.AVAILABLE, sold_at__isnull=True)
        _map = {r["duration"]: r["n"] for r in _dispo.values("duration").annotate(n=Count("id"))}
        restants = sum(_map.values())
        restants_par_duree = [
            {"label": _dur_labels.get(d, d), "n": _map[d]} for d in _dur_order if _map.get(d)
        ]
        agg = owned.aggregate(
            nb=Count("id"),
            brut=Sum("price_xof"),
            commission=Sum("commission_amount_xof"),
        )
        revendeurs.append({
            "user": rev,
            "nb_tickets": agg["nb"] or 0,
            "ca_xof": agg["brut"] or Decimal("0"),
            "commission_xof": agg["commission"] or Decimal("0"),
            "tickets_restants": restants,
            "stock_bas": restants <= seuil_stock,
            "restants_par_duree": restants_par_duree,
        })

    return render(request, "wifi_zone/admin_revendeur_list.html", {
        "revendeurs": revendeurs,
        "seuil_stock": seuil_stock,
        "new_credential": request.session.pop("rev_new_credential", None),
    })


@login_required
@require_POST
def revendeur_set_password(request: HttpRequest, pk: int) -> HttpResponse:
    """Génère (ou réinitialise) le mot de passe d'un revendeur et l'affiche une fois
    à l'admin pour qu'il le transmette. Admin uniquement."""
    if not getattr(request.user, "is_admin_role", False):
        raise PermissionDenied

    tid = None if user_sees_all_tenants(request.user) else getattr(request.user, "tenant_id", None)
    qs = User.objects.filter(pk=pk, role=User.Role.REVENDEUR)
    if tid:
        qs = qs.filter(tenant_id=tid)
    rev = get_object_or_404(qs)

    import secrets
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # sans caractères ambigus (0/O, 1/I/l)
    pwd = "".join(secrets.choice(alphabet) for _ in range(8))
    rev.set_password(pwd)
    rev.save(update_fields=["password"])

    request.session["rev_new_credential"] = {
        "name": rev.get_full_name() or rev.username,
        "username": rev.username,
        "password": pwd,
        "phone": (getattr(rev, "phone", "") or "").strip(),
    }
    messages.success(request, f"Nouveau mot de passe généré pour {rev.get_full_name() or rev.username}.")
    return redirect("wifi_zone:admin_revendeur_list")


# ── 5. IMPRESSION PDF ─────────────────────────────────────────────────────────

@login_required
def print_batch_pdf(request: HttpRequest, batch_pk: int) -> HttpResponse:
    """Génère un PDF imprimable pour tous les tickets d'un lot."""
    _ensure_revendeur_or_admin(request.user)
    user = request.user

    batch_qs = WifiTicketBatch.objects.select_related("site")
    if not user_sees_all_tenants(user):
        tid = getattr(user, "tenant_id", None)
        batch_qs = batch_qs.filter(site__tenant_id=tid) if tid else batch_qs.none()

    batch = get_object_or_404(batch_qs, pk=batch_pk)
    tickets = Ticket.objects.filter(batch=batch).select_related("site").order_by("code")

    title = f"Tickets {batch.site.site_id} — {batch.get_duration_display()} — {batch.unit_price_xof} XOF"
    pdf_bytes = generate_tickets_pdf(tickets, title=title)

    filename = f"tickets_{batch.site.site_id}_{batch.duration}_{batch.pk}.pdf"
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def print_tickets_pdf(request: HttpRequest) -> HttpResponse:
    """Génère un PDF pour les tickets sélectionnés (IDs passés en GET ?ids=1,2,3)."""
    _ensure_revendeur_or_admin(request.user)
    user = request.user

    raw_ids = request.GET.get("ids", "")
    try:
        pks = [int(i) for i in raw_ids.split(",") if i.strip().isdigit()]
    except ValueError:
        pks = []

    if not pks:
        return HttpResponse("Aucun ticket sélectionné.", status=400)

    tickets_qs = Ticket.objects.filter(pk__in=pks).select_related("site")
    if not user_sees_all_tenants(user):
        tid = getattr(user, "tenant_id", None)
        tickets_qs = tickets_qs.filter(site__tenant_id=tid) if tid else tickets_qs.none()

    tickets = list(tickets_qs.order_by("code"))
    if not tickets:
        return HttpResponse("Aucun ticket accessible.", status=403)

    pdf_bytes = generate_tickets_pdf(tickets, title="Tickets Wi-Fi Zone")
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="tickets.pdf"'
    return response


# ── 6. ABONNÉS DOMICILE ───────────────────────────────────────────────────────

def _tenant_subscribers(user):
    qs = WiFiSimpleSubscriber.objects.select_related("site", "plan", "cpe_device")
    if user_sees_all_tenants(user):
        return qs
    tid = getattr(user, "tenant_id", None)
    return qs.filter(site__tenant_id=tid) if tid else qs.none()


@login_required
def abonne_list(request: HttpRequest) -> HttpResponse:
    _ensure_admin_or_tech(request.user)
    qs = _tenant_subscribers(request.user).order_by("-created_at")

    status_filter = request.GET.get("status", "")
    site_filter = request.GET.get("site", "")
    q = request.GET.get("q", "").strip()

    if status_filter:
        qs = qs.filter(status=status_filter)
    if site_filter:
        qs = qs.filter(site__site_id=site_filter)
    if q:
        qs = qs.filter(Q(full_name__icontains=q) | Q(phone__icontains=q) | Q(mac_address__icontains=q))

    sites = list(_tenant_sites(request.user).order_by("name"))
    now = timezone.now()
    expiring_soon = qs.filter(expires_at__lte=now + timezone.timedelta(days=7), expires_at__gte=now).count()

    context = {
        "subscribers": qs,
        "sites": sites,
        "status_choices": WiFiSimpleSubscriber.Status.choices,
        "status_filter": status_filter,
        "site_filter": site_filter,
        "q": q,
        "expiring_soon": expiring_soon,
        "now": now,
    }
    return render(request, "wifi_zone/abonne_list.html", context)


@login_required
def abonne_detail(request: HttpRequest, pk: int) -> HttpResponse:
    _ensure_admin_or_tech(request.user)
    qs = _tenant_subscribers(request.user)
    subscriber = get_object_or_404(qs, pk=pk)
    tickets_plainte = TicketPlainte.objects.filter(subscriber=subscriber).order_by("-created_at")[:10]
    context = {
        "subscriber": subscriber,
        "tickets_plainte": tickets_plainte,
    }
    return render(request, "wifi_zone/abonne_detail.html", context)


@login_required
@require_POST
def abonne_action(request: HttpRequest, pk: int) -> JsonResponse:
    """ACTIVER / SUSPENDRE / RENOUVELER / MODIFIER_VITESSE."""
    _ensure_admin_or_tech(request.user)
    qs = _tenant_subscribers(request.user)
    subscriber = get_object_or_404(qs, pk=pk)
    action = request.POST.get("action", "")
    ip = request.META.get("REMOTE_ADDR")

    if action == "activer":
        ok, err = activate_subscriber(subscriber, performed_by=request.user, ip_address=ip)
        if ok:
            _maybe_send_whatsapp_bienvenue(subscriber)
    elif action == "suspendre":
        ok, err = suspend_subscriber(subscriber, performed_by=request.user, ip_address=ip)
        if ok:
            _maybe_send_whatsapp_suspension(subscriber)
    elif action == "reactiver":
        ok, err = activate_subscriber(subscriber, performed_by=request.user, ip_address=ip)
    elif action == "modifier_vitesse":
        try:
            speed = int(request.POST.get("speed_mbps", "0"))
        except ValueError:
            return JsonResponse({"ok": False, "error": "Vitesse invalide."}, status=400)
        if speed <= 0:
            return JsonResponse({"ok": False, "error": "Vitesse doit être > 0 Mbps."}, status=400)
        ok, err = update_subscriber_speed(subscriber, speed, performed_by=request.user, ip_address=ip)
    else:
        return JsonResponse({"ok": False, "error": "Action inconnue."}, status=400)

    return JsonResponse({"ok": ok, "error": err, "status": subscriber.status})


def _maybe_send_whatsapp_bienvenue(subscriber):
    try:
        from apps.notifications.whatsapp import WhatsAppService, msg_bienvenue
        svc = WhatsAppService()
        plan_name = subscriber.plan.name if subscriber.plan else "—"
        speed = f"{subscriber.plan.speed_mbps} Mbps" if subscriber.plan else "—"
        expires = subscriber.expires_at.strftime("%d/%m/%Y")
        svc.send(
            subscriber.effective_whatsapp_phone,
            msg_bienvenue(subscriber.full_name, plan_name, speed, expires),
            tenant_id=getattr(subscriber.site, "tenant_id", None),
        )
    except Exception:
        pass


def _maybe_send_whatsapp_suspension(subscriber):
    try:
        from apps.notifications.whatsapp import WhatsAppService, msg_suspension
        svc = WhatsAppService()
        prix = str(subscriber.plan.price_xof) if subscriber.plan else "—"
        expires = subscriber.expires_at.strftime("%d/%m/%Y")
        svc.send(
            subscriber.effective_whatsapp_phone,
            msg_suspension(subscriber.full_name, expires, prix),
            tenant_id=getattr(subscriber.site, "tenant_id", None),
        )
    except Exception:
        pass


# ── 7. TICKETS PLAINTE ────────────────────────────────────────────────────────

def _tenant_tickets(user):
    qs = TicketPlainte.objects.select_related("subscriber", "assigned_to")
    if user_sees_all_tenants(user):
        return qs
    tid = getattr(user, "tenant_id", None)
    return qs.filter(tenant_id=tid) if tid else qs.none()


@login_required
def ticket_plainte_list(request: HttpRequest) -> HttpResponse:
    _ensure_admin_or_tech(request.user)
    qs = _tenant_tickets(request.user).order_by("-created_at")

    status_filter = request.GET.get("status", "")
    priority_filter = request.GET.get("priority", "")
    view_mode = request.GET.get("view", "list")

    if status_filter:
        qs = qs.filter(status=status_filter)
    if priority_filter:
        qs = qs.filter(priority=priority_filter)

    kanban_columns = []
    if view_mode == "kanban":
        for s, label in TicketPlainte.Status.choices:
            kanban_columns.append({
                "status": s,
                "label": label,
                "tickets": list(qs.filter(status=s)[:50]),
            })

    context = {
        "tickets": qs[:100],
        "kanban_columns": kanban_columns,
        "view_mode": view_mode,
        "status_choices": TicketPlainte.Status.choices,
        "priority_choices": TicketPlainte.Priority.choices,
        "status_filter": status_filter,
        "priority_filter": priority_filter,
        "counts": {
            "nouveau": qs.filter(status=TicketPlainte.Status.NOUVEAU).count(),
            "en_cours": qs.filter(status=TicketPlainte.Status.EN_COURS).count(),
            "resolu": qs.filter(status=TicketPlainte.Status.RESOLU).count(),
        },
    }
    return render(request, "wifi_zone/ticket_plainte_list.html", context)


@login_required
@require_POST
def ticket_plainte_update(request: HttpRequest, pk: int) -> JsonResponse:
    _ensure_admin_or_tech(request.user)
    qs = _tenant_tickets(request.user)
    ticket = get_object_or_404(qs, pk=pk)

    new_status = request.POST.get("status", "")
    notes = request.POST.get("resolution_notes", "").strip()
    assigned_to_id = request.POST.get("assigned_to_id", "")

    if new_status and new_status in dict(TicketPlainte.Status.choices):
        ticket.status = new_status
    if notes:
        ticket.resolution_notes = notes
    if assigned_to_id:
        ticket.assigned_to_id = int(assigned_to_id)
    ticket.save()

    if new_status == TicketPlainte.Status.RESOLU and ticket.subscriber:
        _reply_whatsapp_ticket(ticket)

    return JsonResponse({"ok": True, "status": ticket.status, "reference": ticket.reference})


@login_required
@require_POST
def ticket_plainte_reply(request: HttpRequest, pk: int) -> JsonResponse:
    _ensure_admin_or_tech(request.user)
    qs = _tenant_tickets(request.user)
    ticket = get_object_or_404(qs, pk=pk)
    msg_text = request.POST.get("message", "").strip()
    if not msg_text:
        return JsonResponse({"ok": False, "error": "Message vide."}, status=400)

    phone = ""
    if ticket.subscriber:
        phone = ticket.subscriber.effective_whatsapp_phone
    elif ticket.phone_from:
        phone = ticket.phone_from

    if not phone:
        return JsonResponse({"ok": False, "error": "Numéro destinataire inconnu."}, status=400)

    from apps.notifications.whatsapp import WhatsAppService
    svc = WhatsAppService()
    ok, err = svc.send(phone, msg_text, tenant_id=getattr(ticket, "tenant_id", None))
    return JsonResponse({"ok": ok, "error": err})


def _reply_whatsapp_ticket(ticket):
    try:
        from apps.notifications.whatsapp import WhatsAppService, msg_ticket_reponse
        if ticket.subscriber:
            phone = ticket.subscriber.effective_whatsapp_phone
        elif ticket.phone_from:
            phone = ticket.phone_from
        else:
            return
        svc = WhatsAppService()
        svc.send(phone, msg_ticket_reponse(ticket.reference), tenant_id=ticket.tenant_id)
    except Exception:
        pass


# ── 8. DASHBOARD WIFI ZONES ──────────────────────────────────────────────────

_DURATION_LABELS = {"3h": "3 Heures", "1d": "24 Heures", "5j": "5 Jours", "1w": "7 Jours", "30j": "30 Jours", "illimite": "Illimité"}


def _get_revendeurs_qs(user):
    qs = User.objects.filter(role=User.Role.REVENDEUR)
    if not user_sees_all_tenants(user):
        tid = getattr(user, "tenant_id", None)
        return qs.filter(tenant_id=tid) if tid else qs.none()
    return qs


def _revendeur_ticket_owner(revendeur) -> Q:
    """Rattache les tickets au revendeur par vendeur explicite ou par préfixe."""
    owner = Q(sold_by=revendeur)
    prefix = (getattr(revendeur, "ticket_prefix", "") or "").strip().upper()
    if prefix:
        owner |= Q(code__startswith=prefix)
    return owner


@login_required
def zones_dashboard(request: HttpRequest) -> HttpResponse:
    """Tableau de bord : vue globale de tous les revendeurs Wi-Fi Zone."""
    if not getattr(request.user, "is_admin_role", False):
        raise PermissionDenied

    today = timezone.now().date()
    month_start = today.replace(day=1)

    revendeurs_qs = _get_revendeurs_qs(request.user).select_related(
        "site", "tenant", "mikrotik__site"
    )
    revendeurs_list = list(revendeurs_qs)

    # Bulk-fetch hotspot data once per MikroTik device (statut + sessions)
    mikrotik_ids = {rev.mikrotik_id for rev in revendeurs_list if rev.mikrotik_id}
    device_macs: dict[int, set[str]] = {}
    device_sessions: dict[int, list[dict]] = {}
    if mikrotik_ids:
        from apps.core.models import NetworkDevice as ND
        for dev in ND.objects.filter(pk__in=mikrotik_ids, is_active=True):
            device_macs[dev.pk] = fetch_mikrotik_hotspot_hosts(dev)
            device_sessions[dev.pk] = fetch_mikrotik_hotspot_active_details(dev)

    rows = []
    for rev in revendeurs_list:
        # Statut en ligne : MAC antenne présente dans /ip hotspot host
        en_ligne = False
        if rev.mac_antenne and rev.mikrotik_id:
            mac_norm = rev.mac_antenne.upper().replace("-", ":")
            en_ligne = mac_norm in device_macs.get(rev.mikrotik_id, set())

        # Clients connectés : sessions dont le username commence par le préfixe
        clients_connectes = 0
        if rev.ticket_prefix and rev.mikrotik_id:
            prefix = rev.ticket_prefix.upper()
            clients_connectes = sum(
                1 for s in device_sessions.get(rev.mikrotik_id, [])
                if str(s.get("user", "")).upper().startswith(prefix)
            )

        # Rattachement par sold_by OU préfixe de code (codes "VI3630").
        prefix = (getattr(rev, "ticket_prefix", "") or "").strip().upper()
        owner = Q(sold_by=rev)
        if prefix:
            owner |= Q(code__startswith=prefix)
        # Basé sur l'ACTIVATION (used_at), pas la fabrication : ce sont les
        # tickets réellement consommés qui comptent, le jour où ils l'ont été.
        activated = Ticket.objects.filter(
            owner,
            status__in=[Ticket.Status.USED, Ticket.Status.EXPIRED],
        )
        today_agg = activated.filter(used_at__date=today).aggregate(
            count=Count("id"),
            brut=Sum("price_xof"),
        )
        month_agg = activated.filter(used_at__date__gte=month_start).aggregate(
            brut=Sum("price_xof")
        )

        rows.append({
            "user": rev,
            "en_ligne": en_ligne,
            "clients_connectes": clients_connectes,
            "tickets_aujourd_hui": today_agg["count"] or 0,
            "revenus_jour": today_agg["brut"] or Decimal("0"),
            "revenus_mois": month_agg["brut"] or Decimal("0"),
            "prochaine_echeance": rev.date_expiration,
            "solde": rev.balance_xof,
            "type_revendeur": rev.type_revendeur,
            "is_partenaire": getattr(rev, "is_revendeur_partenaire", False),
        })

    context = {
        "revendeurs": rows,
        "today": today,
        "nb_en_ligne": sum(1 for r in rows if r["en_ligne"]),
        "total_clients": sum(r["clients_connectes"] for r in rows),
        "total_jour": sum(r["revenus_jour"] for r in rows),
        "total_mois": sum(r["revenus_mois"] for r in rows),
    }
    return render(request, "wifi_zone/zones_dashboard.html", context)


@login_required
def zone_daily_report(request: HttpRequest, revendeur_id: int) -> HttpResponse:
    """Rapport journalier détaillé pour un revendeur Wi-Fi Zone."""
    if not getattr(request.user, "is_admin_role", False):
        raise PermissionDenied

    rev = get_object_or_404(_get_revendeurs_qs(request.user).select_related("site"), pk=revendeur_id)

    date_str = request.GET.get("date", "")
    try:
        selected_date = date_type.fromisoformat(date_str)
    except (ValueError, TypeError):
        selected_date = timezone.now().date()

    # Rattachement des tickets au revendeur : sold_by OU préfixe de code
    # (codes "VI3630" — préfixe collé, sans tiret).
    prefix = (getattr(rev, "ticket_prefix", "") or "").strip().upper()
    owner = Q(sold_by=rev)
    if prefix:
        owner |= Q(code__startswith=prefix)

    # Base du rapport : tickets ACTIVÉS ce jour-là (used_at), quelle que soit
    # leur date de fabrication. C'est ce qui a réellement rapporté ce jour.
    tickets = (
        Ticket.objects.filter(
            owner,
            used_at__date=selected_date,
            status__in=[Ticket.Status.USED, Ticket.Status.EXPIRED],
        )
        .select_related("site")
        .order_by("used_at")
    )
    # Information seulement : tickets fabriqués ce jour-là.
    count_generated = Ticket.objects.filter(
        owner, created_at__date=selected_date
    ).count()

    agg = tickets.aggregate(
        count=Count("id"),
        brut=Sum("price_xof"),
        commission=Sum("commission_amount_xof"),
        net=Sum("net_to_isp_xof"),
    )

    from django.db.models.functions import ExtractHour
    hourly = (
        tickets.annotate(heure=ExtractHour("used_at"))
        .values("heure")
        .annotate(count=Count("id"), total=Sum("price_xof"))
        .order_by("heure")
    )
    hours_count = [0] * 24
    hours_revenue = [0] * 24
    for entry in hourly:
        h = entry["heure"]
        if h is None:
            continue
        hours_count[h] = entry["count"]
        hours_revenue[h] = int(entry["total"] or 0)

    context = {
        "revendeur": rev,
        "selected_date": selected_date,
        "tickets": tickets,
        "count_generated": count_generated,
        "count": agg["count"] or 0,
        "brut_xof": agg["brut"] or Decimal("0"),
        "commission_xof": agg["commission"] or Decimal("0"),
        "net_xof": agg["net"] or Decimal("0"),
        "hours_labels": json.dumps(list(range(24))),
        "hours_count": json.dumps(hours_count),
        "hours_revenue": json.dumps(hours_revenue),
        "duration_labels": _DURATION_LABELS,
    }
    return render(request, "wifi_zone/zone_daily_report.html", context)


@login_required
def zone_monthly_report(request: HttpRequest, revendeur_id: int) -> HttpResponse:
    """Rapport mensuel avec graphiques et comparaison mois précédent."""
    if not getattr(request.user, "is_admin_role", False):
        raise PermissionDenied

    rev = get_object_or_404(_get_revendeurs_qs(request.user).select_related("site"), pk=revendeur_id)

    import calendar
    today = timezone.now().date()
    try:
        year = int(request.GET.get("year", today.year))
        month = int(request.GET.get("month", today.month))
        if not 1 <= month <= 12:
            raise ValueError
    except (ValueError, TypeError):
        year, month = today.year, today.month

    month_start = date_type(year, month, 1)
    month_end = date_type(year, month, calendar.monthrange(year, month)[1])
    prev_month = month - 1 if month > 1 else 12
    prev_year = year if month > 1 else year - 1
    prev_start = date_type(prev_year, prev_month, 1)
    prev_end = date_type(prev_year, prev_month, calendar.monthrange(prev_year, prev_month)[1])

    tickets_base = Ticket.objects.filter(_revendeur_ticket_owner(rev))
    generated_month = tickets_base.filter(
        created_at__date__range=(month_start, month_end)
    )
    activated_month = tickets_base.filter(
        used_at__date__range=(month_start, month_end),
        status__in=[Ticket.Status.USED, Ticket.Status.EXPIRED],
    )

    from datetime import timedelta
    from django.db.models.functions import TruncDate
    daily_qs = (
        activated_month.annotate(day=TruncDate("used_at"))
        .values("day")
        .annotate(count=Count("id"), total=Sum("price_xof"))
        .order_by("day")
    )
    daily_map = {e["day"]: e for e in daily_qs}
    days_labels, days_revenue, days_count = [], [], []
    cur = month_start
    while cur <= month_end:
        days_labels.append(cur.strftime("%d"))
        e = daily_map.get(cur)
        days_revenue.append(int(e["total"] or 0) if e else 0)
        days_count.append(e["count"] if e else 0)
        cur += timedelta(days=1)

    count_generated = generated_month.count()
    month_agg = activated_month.aggregate(
        count=Count("id"),
        brut=Sum("price_xof"),
        commission=Sum("commission_amount_xof"),
        net=Sum("net_to_isp_xof"),
    )
    prev_agg = tickets_base.filter(
        used_at__date__range=(prev_start, prev_end),
        status__in=[Ticket.Status.USED, Ticket.Status.EXPIRED],
    ).aggregate(count=Count("id"), brut=Sum("price_xof"))

    top_durations = (
        activated_month.values("duration")
        .annotate(count=Count("id"), total=Sum("price_xof"))
        .order_by("-count")
    )
    top_dur = [
        {
            "label": _DURATION_LABELS.get(d["duration"], d["duration"]),
            "count": d["count"],
            "total": d["total"] or Decimal("0"),
        }
        for d in top_durations
    ]

    months = [(i, date_type(year, i, 1).strftime("%B")) for i in range(1, 13)]

    context = {
        "revendeur": rev,
        "year": year,
        "month": month,
        "month_name": month_start.strftime("%B %Y"),
        "days_labels": json.dumps(days_labels),
        "days_revenue": json.dumps(days_revenue),
        "days_count": json.dumps(days_count),
        "count_generated": count_generated,
        "count": month_agg["count"] or 0,
        "brut_xof": month_agg["brut"] or Decimal("0"),
        "commission_xof": month_agg["commission"] or Decimal("0"),
        "net_xof": month_agg["net"] or Decimal("0"),
        "prev_count": prev_agg["count"] or 0,
        "prev_brut_xof": prev_agg["brut"] or Decimal("0"),
        "top_durations": top_dur,
        "months": months,
        "years": range(today.year - 2, today.year + 1),
    }
    return render(request, "wifi_zone/zone_monthly_report.html", context)


@login_required
def zone_daily_report_csv(request: HttpRequest, revendeur_id: int) -> HttpResponse:
    """Export CSV du rapport journalier d'un revendeur."""
    if not getattr(request.user, "is_admin_role", False):
        raise PermissionDenied

    rev = get_object_or_404(_get_revendeurs_qs(request.user), pk=revendeur_id)

    date_str = request.GET.get("date", "")
    try:
        selected_date = date_type.fromisoformat(date_str)
    except (ValueError, TypeError):
        selected_date = timezone.now().date()

    tickets = (
        Ticket.objects.filter(
            _revendeur_ticket_owner(rev),
            used_at__date=selected_date,
            status__in=[Ticket.Status.USED, Ticket.Status.EXPIRED],
        )
        .select_related("site")
        .order_by("used_at")
    )

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Heure", "Code", "Durée", "Site", "Prix (XOF)",
        "Commission (XOF)", "Net FAI (XOF)", "Statut", "Heure validation",
    ])
    for t in tickets:
        writer.writerow([
            t.created_at.strftime("%H:%M"),
            t.code,
            _DURATION_LABELS.get(t.duration, t.duration),
            t.site.name if t.site else "",
            int(t.price_xof),
            int(t.commission_amount_xof),
            int(t.net_to_isp_xof),
            t.get_status_display(),
            t.used_at.strftime("%H:%M") if t.used_at else "",
        ])

    content = "﻿" + output.getvalue()
    fname = f"rapport_{rev.username}_{selected_date}.csv"
    response = HttpResponse(content, content_type="text/csv; charset=utf-8-sig")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


# ── 9. RAPPORT DÉTAILLÉ REVENDEUR (période : jour / semaine / mois) ──────────

def _parse_period_range(request: HttpRequest) -> tuple[str, "date_type", "date_type", int, int]:
    """Retourne (period, date_start, date_end, year, month) selon les GET params."""
    from datetime import timedelta
    import calendar as _cal

    today = timezone.now().date()
    period = request.GET.get("period", "day")
    year = today.year
    month = today.month

    if period == "month":
        try:
            year = int(request.GET.get("year", today.year))
            month = int(request.GET.get("month", today.month))
            if not 1 <= month <= 12:
                raise ValueError
        except (ValueError, TypeError):
            year, month = today.year, today.month
        date_start = date_type(year, month, 1)
        date_end = date_type(year, month, _cal.monthrange(year, month)[1])
    elif period == "week":
        try:
            date_start = date_type.fromisoformat(request.GET.get("date", ""))
        except (ValueError, TypeError):
            date_start = today
        date_start = date_start - timedelta(days=date_start.weekday())
        date_end = date_start + timedelta(days=6)
    else:  # day
        period = "day"
        try:
            date_start = date_type.fromisoformat(request.GET.get("date", ""))
        except (ValueError, TypeError):
            date_start = today
        date_end = date_start

    return period, date_start, date_end, year, month


@login_required
def zone_detail_report(request: HttpRequest, revendeur_id: int) -> HttpResponse:
    """Rapport détaillé d'un revendeur avec sélecteur de période (jour/semaine/mois)."""
    if not getattr(request.user, "is_admin_role", False):
        raise PermissionDenied

    rev = get_object_or_404(
        _get_revendeurs_qs(request.user).select_related("site"), pk=revendeur_id
    )
    today = timezone.now().date()
    period, date_start, date_end, year, month = _parse_period_range(request)

    owned_tickets = Ticket.objects.filter(_revendeur_ticket_owner(rev))
    count_generated = owned_tickets.filter(
        created_at__date__range=(date_start, date_end)
    ).count()
    tickets = (
        owned_tickets.filter(
            used_at__date__range=(date_start, date_end),
            status__in=[Ticket.Status.USED, Ticket.Status.EXPIRED],
        )
        .select_related("site")
        .order_by("used_at")
    )
    agg = tickets.aggregate(
        count=Count("id"),
        brut=Sum("price_xof"),
        commission=Sum("commission_amount_xof"),
        net=Sum("net_to_isp_xof"),
    )

    # Données graphique
    if period == "day":
        from django.db.models.functions import ExtractHour
        hourly = (
            tickets.annotate(heure=ExtractHour("used_at"))
            .values("heure")
            .annotate(count=Count("id"), total=Sum("price_xof"))
            .order_by("heure")
        )
        ch_count = [0] * 24
        ch_revenue = [0] * 24
        for e in hourly:
            ch_count[e["heure"]] = e["count"]
            ch_revenue[e["heure"]] = int(e["total"] or 0)
        chart_labels = json.dumps([f"{h}h" for h in range(24)])
        chart_count = json.dumps(ch_count)
        chart_revenue = json.dumps(ch_revenue)
    else:
        from datetime import timedelta
        from django.db.models.functions import TruncDate
        daily_qs = (
            tickets.annotate(day=TruncDate("used_at"))
            .values("day")
            .annotate(count=Count("id"), total=Sum("price_xof"))
            .order_by("day")
        )
        daily_map = {e["day"]: e for e in daily_qs}
        ch_labels_list, ch_count_list, ch_revenue_list = [], [], []
        cur = date_start
        while cur <= date_end:
            e = daily_map.get(cur)
            ch_labels_list.append(cur.strftime("%d/%m"))
            ch_count_list.append(e["count"] if e else 0)
            ch_revenue_list.append(int(e["total"] or 0) if e else 0)
            cur += timedelta(days=1)
        chart_labels = json.dumps(ch_labels_list)
        chart_count = json.dumps(ch_count_list)
        chart_revenue = json.dumps(ch_revenue_list)

    context = {
        "revendeur": rev,
        "period": period,
        "date_start": date_start,
        "date_end": date_end,
        "selected_date": date_start,
        "year": year,
        "month": month,
        "today": today,
        "tickets": tickets,
        "count_generated": count_generated,
        "count": agg["count"] or 0,
        "brut_xof": agg["brut"] or Decimal("0"),
        "commission_xof": agg["commission"] or Decimal("0"),
        "net_xof": agg["net"] or Decimal("0"),
        "chart_labels": chart_labels,
        "chart_count": chart_count,
        "chart_revenue": chart_revenue,
        "duration_labels": _DURATION_LABELS,
        "months": [(i, date_type(today.year, i, 1).strftime("%B")) for i in range(1, 13)],
        "years": range(today.year - 2, today.year + 1),
    }
    return render(request, "wifi_zone/zone_detail_report.html", context)


@login_required
def zone_detail_report_csv(request: HttpRequest, revendeur_id: int) -> HttpResponse:
    """Export CSV du rapport détaillé (période variable)."""
    if not getattr(request.user, "is_admin_role", False):
        raise PermissionDenied

    rev = get_object_or_404(_get_revendeurs_qs(request.user), pk=revendeur_id)
    period, date_start, date_end, _year, _month = _parse_period_range(request)

    tickets = (
        Ticket.objects.filter(
            _revendeur_ticket_owner(rev),
            used_at__date__range=(date_start, date_end),
            status__in=[Ticket.Status.USED, Ticket.Status.EXPIRED],
        )
        .select_related("site")
        .order_by("used_at")
    )

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Date", "Heure", "Code", "Durée", "Site", "Prix (XOF)",
        "Commission (XOF)", "Net FAI (XOF)", "Statut", "Heure validation",
    ])
    for t in tickets:
        writer.writerow([
            t.created_at.strftime("%d/%m/%Y"),
            t.created_at.strftime("%H:%M"),
            t.code,
            _DURATION_LABELS.get(t.duration, t.duration),
            t.site.name if t.site else "",
            int(t.price_xof),
            int(t.commission_amount_xof),
            int(t.net_to_isp_xof),
            t.get_status_display(),
            t.used_at.strftime("%d/%m/%Y %H:%M") if t.used_at else "",
        ])

    period_label = {"day": date_start.isoformat(), "week": f"semaine_{date_start}", "month": f"{_year}-{_month:02d}"}
    fname = f"rapport_{rev.username}_{period_label.get(period, date_start)}.csv"
    content = "﻿" + output.getvalue()
    response = HttpResponse(content, content_type="text/csv; charset=utf-8-sig")
    response["Content-Disposition"] = f'attachment; filename="{fname}"'
    return response


# ── 10. TICKETS IMPRIMÉS (listing + sync status) ─────────────────────────────

@login_required
def tickets_imprime_list(request: HttpRequest) -> HttpResponse:
    """Liste paginée des tickets Wi-Fi Zone avec statut sync hotspot et uptime en temps réel."""
    _ensure_admin_or_tech(request.user)

    sites = list(_tenant_sites(request.user).order_by("name"))

    qs = Ticket.objects.select_related("site", "batch", "sold_by").order_by("-created_at")
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        qs = qs.filter(site__tenant_id=tid) if tid else qs.none()

    site_filter = request.GET.get("site", "")
    batch_filter = request.GET.get("batch", "")
    status_filter = request.GET.get("status", "")
    q = request.GET.get("q", "").strip()

    if site_filter:
        qs = qs.filter(site__site_id=site_filter)
    if batch_filter:
        try:
            qs = qs.filter(batch_id=int(batch_filter))
        except ValueError:
            pass
    if status_filter:
        qs = qs.filter(status=status_filter)
    if q:
        qs = qs.filter(Q(code__icontains=q))

    tickets = list(qs[:200])

    # Fetch uptime per site (one API call per unique MikroTik)
    from .router_control import resolve_wifi_zone_mikrotik_for_site
    site_ids_needed = {t.site_id for t in tickets}
    site_user_map: dict[int, dict[str, dict]] = {}
    for site_obj in sites:
        if site_obj.pk in site_ids_needed:
            device = resolve_wifi_zone_mikrotik_for_site(site_obj)
            if device:
                try:
                    from apps.core.services.routeros_client import RouterOSClient, RouterOSError
                    with RouterOSClient(device) as client:
                        rows = client.hotspot_all_users()
                        active_rows = client.hotspot_active_details()
                    active_map = {r.get("user", ""): r for r in active_rows if r.get("user")}
                    site_user_map[site_obj.pk] = {
                        r.get("name", ""): {
                            "bytes_in": r.get("bytes-in", "0"),
                            "bytes_out": r.get("bytes-out", "0"),
                            "disabled": r.get("disabled", "false"),
                            "uptime": active_map.get(r.get("name", ""), {}).get("uptime", ""),
                        }
                        for r in rows if r.get("name")
                    }
                except Exception:
                    site_user_map[site_obj.pk] = {}
            else:
                site_user_map[site_obj.pk] = {}

    enriched = []
    for t in tickets:
        user_info = site_user_map.get(t.site_id, {}).get(t.code, None)
        enriched.append({
            "ticket": t,
            "on_router": user_info is not None,
            "uptime": user_info.get("uptime", "") if user_info else "",
            "sync_icon": (
                "ok" if (t.hotspot_synced_at and not t.hotspot_sync_error)
                else ("error" if t.hotspot_sync_error
                      else "pending")
            ),
            "mac_address": t.mac_address or "",
            "first_used_at": t.first_used_at,
        })

    batches_qs = WifiTicketBatch.objects.select_related("site", "created_by").annotate(
        ticket_count=Count("tickets")
    ).order_by("-created_at")
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        batches_qs = batches_qs.filter(site__tenant_id=tid) if tid else batches_qs.none()
    batches = list(batches_qs[:50])

    nb_unsynced_qs = Ticket.objects.filter(hotspot_synced_at__isnull=True)
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        nb_unsynced_qs = nb_unsynced_qs.filter(site__tenant_id=tid) if tid else nb_unsynced_qs.none()

    context = {
        "enriched": enriched,
        "sites": sites,
        "batches": batches,
        "site_filter": site_filter,
        "batch_filter": batch_filter,
        "status_filter": status_filter,
        "q": q,
        "status_choices": Ticket.Status.choices,
        "total": len(enriched),
        "nb_unsynced": nb_unsynced_qs.count(),
    }
    return render(request, "wifi_zone/tickets_imprime_list.html", context)


# ── 11. SUPPRESSION TICKET ────────────────────────────────────────────────────

@login_required
@require_POST
def ticket_delete(request: HttpRequest, pk: int) -> JsonResponse:
    """
    Supprime un ticket.
    - MikroTik joignable : retire l'utilisateur hotspot (absent = succès), puis supprime DB.
    - MikroTik injoignable : retourne connection_failed=True sans supprimer.
    - force=1 : saute le MikroTik, supprime uniquement de la DB.
    """
    _ensure_admin_or_tech(request.user)

    qs = Ticket.objects.select_related("site")
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        qs = qs.filter(site__tenant_id=tid) if tid else qs.none()

    ticket = get_object_or_404(qs, pk=pk)
    force = request.POST.get("force") == "1"

    from .router_control import resolve_wifi_zone_mikrotik_for_site
    from apps.core.services.routeros_client import RouterOSClient, RouterOSError
    from apps.monitoring.audit import log_router_action
    from django.conf import settings as _settings

    ip_address = request.META.get("REMOTE_ADDR")
    dry_run = bool(getattr(_settings, "ROUTER_CONTROL_DRY_RUN", False))
    device = resolve_wifi_zone_mikrotik_for_site(ticket.site)

    if device and not force:
        code = ticket.code.strip()
        try:
            with RouterOSClient(device) as client:
                ok = client.hotspot_user_remove(code)
            log_router_action(
                device,
                "hotspot_remove",
                target=code,
                command_sent=f"hotspot user remove [find name={code}]",
                success=ok,
                error_message="" if ok else "Utilisateur absent ou erreur RouterOS.",
                dry_run=dry_run,
                performed_by=request.user,
                ip_address=ip_address,
            )
        except RouterOSError as exc:
            return JsonResponse({
                "ok": False,
                "error": f"MikroTik inaccessible : {exc}",
                "connection_failed": True,
            })

    ticket.delete()
    return JsonResponse({"ok": True})


@login_required
@require_POST
def ticket_batch_delete(request: HttpRequest, batch_pk: int) -> JsonResponse:
    """
    Supprime tous les tickets d'un lot.
    - Pour chaque ticket : retire du MikroTik (ok=False → absent, on supprime quand même).
    - Si le MikroTik est injoignable (RouterOSError) : retourne connection_failed=True.
    - force=1 : saute le MikroTik, supprime uniquement de la DB.
    """
    _ensure_admin_or_tech(request.user)

    batch_qs = WifiTicketBatch.objects.select_related("site")
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        batch_qs = batch_qs.filter(site__tenant_id=tid) if tid else batch_qs.none()

    batch = get_object_or_404(batch_qs, pk=batch_pk)
    tickets = list(Ticket.objects.filter(batch=batch).select_related("site"))

    from .router_control import resolve_wifi_zone_mikrotik_for_site
    from apps.core.services.routeros_client import RouterOSClient, RouterOSError
    from apps.monitoring.audit import log_router_action
    from django.conf import settings as _settings

    force = request.POST.get("force") == "1"
    deleted = 0
    ip_address = request.META.get("REMOTE_ADDR")
    dry_run = bool(getattr(_settings, "ROUTER_CONTROL_DRY_RUN", False))

    device = resolve_wifi_zone_mikrotik_for_site(batch.site) if tickets else None

    if force or device is None:
        for ticket in tickets:
            ticket.delete()
            deleted += 1
    else:
        try:
            with RouterOSClient(device) as client:
                for ticket in tickets:
                    code = ticket.code.strip()
                    ok = client.hotspot_user_remove(code)
                    log_router_action(
                        device,
                        "hotspot_remove",
                        target=code,
                        command_sent=f"hotspot user remove [find name={code}]",
                        success=ok,
                        error_message="" if ok else "Utilisateur absent ou erreur RouterOS.",
                        dry_run=dry_run,
                        performed_by=request.user,
                        ip_address=ip_address,
                    )
                    ticket.delete()
                    deleted += 1
        except RouterOSError as exc:
            return JsonResponse({
                "ok": False,
                "deleted": deleted,
                "error": f"MikroTik inaccessible : {exc}",
                "connection_failed": True,
            })

    if not Ticket.objects.filter(batch=batch).exists():
        batch.delete()
    return JsonResponse({"ok": True, "deleted": deleted})


# ── 12. RE-SYNCHRONISATION TICKET ─────────────────────────────────────────────

@login_required
@require_POST
def ticket_resync(request: HttpRequest, pk: int) -> JsonResponse:
    """Re-provisionne un ticket sur MikroTik et remet les compteurs à zéro."""
    _ensure_admin_or_tech(request.user)

    qs = Ticket.objects.select_related("site")
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        qs = qs.filter(site__tenant_id=tid) if tid else qs.none()

    ticket = get_object_or_404(qs, pk=pk)

    from .router_control import provision_wifi_zone_hotspot_for_ticket, resolve_wifi_zone_mikrotik_for_site
    from apps.core.services.routeros_client import RouterOSClient, RouterOSError

    ok, err = provision_wifi_zone_hotspot_for_ticket(
        ticket,
        performed_by=request.user,
        ip_address=request.META.get("REMOTE_ADDR"),
    )

    now = timezone.now()
    if ok:
        Ticket.objects.filter(pk=ticket.pk).update(
            hotspot_synced_at=now,
            hotspot_sync_error="",
        )
        return JsonResponse({"ok": True, "synced_at": now.strftime("%d/%m/%Y %H:%M")})
    else:
        Ticket.objects.filter(pk=ticket.pk).update(
            hotspot_synced_at=None,
            hotspot_sync_error=err[:512],
        )
        return JsonResponse({"ok": False, "error": err})


# ── 13. PUSH MANUEL TICKET ────────────────────────────────────────────────────

@login_required
@require_POST
def ticket_push(request: HttpRequest, pk: int) -> JsonResponse:
    """Pousse un ticket unique sur MikroTik (identique à resync, alias explicite)."""
    _ensure_admin_or_tech(request.user)

    qs = Ticket.objects.select_related("site")
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        qs = qs.filter(site__tenant_id=tid) if tid else qs.none()

    ticket = get_object_or_404(qs, pk=pk)

    from .router_control import provision_wifi_zone_hotspot_for_ticket

    ok, err = provision_wifi_zone_hotspot_for_ticket(
        ticket,
        performed_by=request.user,
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    now = timezone.now()
    if ok:
        Ticket.objects.filter(pk=ticket.pk).update(hotspot_synced_at=now, hotspot_sync_error="")
        return JsonResponse({"ok": True, "synced_at": now.strftime("%d/%m/%Y %H:%M")})
    Ticket.objects.filter(pk=ticket.pk).update(hotspot_synced_at=None, hotspot_sync_error=err[:512])
    return JsonResponse({"ok": False, "error": err})


@login_required
@require_POST
def ticket_batch_push(request: HttpRequest, batch_pk: int) -> JsonResponse:
    """Pousse tous les tickets d'un lot sur MikroTik (une seule connexion RouterOS)."""
    _ensure_admin_or_tech(request.user)

    qs = WifiTicketBatch.objects.select_related("site")
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        qs = qs.filter(site__tenant_id=tid) if tid else qs.none()

    batch = get_object_or_404(qs, pk=batch_pk)

    from .router_control import provision_wifi_zone_hotspot_for_batch

    ok_count, errors = provision_wifi_zone_hotspot_for_batch(
        batch,
        performed_by=request.user,
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    return JsonResponse({"ok": True, "pushed": ok_count, "errors": errors})


@login_required
@require_POST
def ticket_push_all_unsynced(request: HttpRequest) -> JsonResponse:
    """Pousse tous les tickets non-synchronisés, groupés par équipement MikroTik."""
    _ensure_admin_or_tech(request.user)

    qs = Ticket.objects.select_related("site").filter(hotspot_synced_at__isnull=True)
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        qs = qs.filter(site__tenant_id=tid) if tid else qs.none()

    tickets = list(qs[:500])
    if not tickets:
        return JsonResponse({"ok": True, "pushed": 0, "errors": []})

    from .router_control import provision_wifi_zone_hotspot_for_device, resolve_wifi_zone_mikrotik_for_site

    # Grouper par device (un seul MikroTik peut couvrir plusieurs sites)
    device_tickets: dict[int, tuple] = {}
    for ticket in tickets:
        device = resolve_wifi_zone_mikrotik_for_site(ticket.site)
        if device is None:
            continue
        if device.pk not in device_tickets:
            device_tickets[device.pk] = (device, [])
        device_tickets[device.pk][1].append(ticket)

    total_ok = 0
    all_errors: list[str] = []
    ip = request.META.get("REMOTE_ADDR")
    for device, device_ticket_list in device_tickets.values():
        ok_count, errors = provision_wifi_zone_hotspot_for_device(
            device,
            device_ticket_list,
            performed_by=request.user,
            ip_address=ip,
        )
        total_ok += ok_count
        all_errors.extend(errors)

    return JsonResponse({"ok": True, "pushed": total_ok, "errors": all_errors})


@login_required
@require_POST
def ticket_sync_mac(request: HttpRequest, pk: int) -> JsonResponse:
    """Remonte MAC/IP/première utilisation depuis MikroTik pour un ticket."""
    _ensure_admin_or_tech(request.user)

    qs = Ticket.objects.select_related("site")
    if not user_sees_all_tenants(request.user):
        tid = getattr(request.user, "tenant_id", None)
        qs = qs.filter(site__tenant_id=tid) if tid else qs.none()

    ticket = get_object_or_404(qs, pk=pk)

    from .router_control import sync_ticket_mac_from_mikrotik

    ok, result = sync_ticket_mac_from_mikrotik(
        ticket,
        performed_by=request.user,
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    if ok:
        return JsonResponse({"ok": True, "mac": result})
    return JsonResponse({"ok": False, "error": result})


# ── 10. WEBHOOK WHATSAPP ───────────────────────────────────────────────────────

@csrf_exempt
def whatsapp_webhook(request: HttpRequest) -> HttpResponse:
    """Reçoit des messages WhatsApp entrants et crée des TicketPlainte."""
    from django.conf import settings as _settings

    verify_token = getattr(_settings, "WHATSAPP_WEBHOOK_VERIFY_TOKEN", "faest-webhook-secret")

    if request.method == "GET":
        token = request.GET.get("hub.verify_token", "")
        challenge = request.GET.get("hub.challenge", "")
        if token == verify_token:
            return HttpResponse(challenge, content_type="text/plain")
        return HttpResponse("Forbidden", status=403)

    if request.method != "POST":
        return HttpResponse(status=405)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return HttpResponse(status=400)

    phone = data.get("phone", "").strip()
    message_text = data.get("message", data.get("text", "")).strip()

    if not message_text:
        return HttpResponse(status=200)

    subscriber = None
    if phone:
        subscriber = (
            WiFiSimpleSubscriber.objects.filter(
                Q(phone=phone) | Q(whatsapp_phone=phone)
            )
            .first()
        )

    tenant_id = None
    if subscriber:
        tenant_id = getattr(subscriber.site, "tenant_id", None)

    if tenant_id is None:
        from apps.tenants.models import Tenant
        tenant = Tenant.objects.first()
        tenant_id = tenant.pk if tenant else None

    if tenant_id is None:
        return HttpResponse(status=200)

    priority = TicketPlainte.classify_priority(message_text)
    ticket = TicketPlainte.objects.create(
        tenant_id=tenant_id,
        subscriber=subscriber,
        phone_from=phone,
        source=TicketPlainte.Source.WHATSAPP,
        message_original=message_text[:2000],
        priority=priority,
        status=TicketPlainte.Status.NOUVEAU,
    )

    from apps.notifications.whatsapp import WhatsAppService, msg_ticket_reponse
    svc = WhatsAppService()
    svc.send(phone, msg_ticket_reponse(ticket.reference), tenant_id=tenant_id)

    return HttpResponse(status=200)


# ── 14. VÉRIFICATION TICKET ─────────────────────────────────────────────────

@login_required
def verify_ticket_page(request: HttpRequest) -> HttpResponse:
    """Page de vérification de ticket avec recherche en temps réel."""
    return render(request, "wifi_zone/verify_ticket.html")


from django.views.decorators.http import require_GET


@require_GET
def api_verify_ticket(request: HttpRequest, code: str) -> JsonResponse:
    """
    API de vérification ticket : consulte la DB Django + MikroTik en temps réel.
    Retourne le statut complet du ticket.
    """
    code = code.strip()
    if not code:
        return JsonResponse({"found": False, "error": "Code vide"})

    ticket = Ticket.objects.select_related("site").filter(code=code).first()
    if not ticket:
        return JsonResponse({"found": False, "code": code})

    from .router_control import resolve_wifi_zone_mikrotik_for_site, resolve_hotspot_profile_for_ticket

    from django.utils import timezone as tz
    now = tz.now()

    # Calculs temporels
    duration_label = dict(Ticket.Duration.choices).get(ticket.duration, ticket.duration)
    activated = ticket.activated_at  # first_used_at or used_at
    expires = ticket.expires_at
    time_consumed = None
    time_remaining = None
    validity_remaining = None

    if activated:
        consumed_delta = now - activated
        time_consumed = str(consumed_delta).split(".")[0]  # H:MM:SS
        # Format jours/heures/minutes
        days_c = consumed_delta.days
        hours_c, rem_c = divmod(consumed_delta.seconds, 3600)
        mins_c = rem_c // 60
        time_consumed = f"{days_c} j {hours_c} h {mins_c} min" if days_c else f"{hours_c} h {mins_c} min"

    if expires:
        if expires > now:
            remaining_delta = expires - now
            days_r = remaining_delta.days
            hours_r, rem_r = divmod(remaining_delta.seconds, 3600)
            mins_r = rem_r // 60
            time_remaining = f"{days_r} j {hours_r} h {mins_r} min" if days_r else f"{hours_r} h {mins_r} min"
            validity_remaining = time_remaining
        else:
            time_remaining = "Expiré"
            validity_remaining = "Expiré"

    # Statut technique via MikroTik (sera enrichi plus bas)
    technical_state = "inactive"
    if ticket.status == "used" and expires and expires > now:
        technical_state = "active"
    elif ticket.status == "expired" or (expires and expires <= now):
        technical_state = "expiré"
    elif ticket.status == "available":
        technical_state = "disponible"

    # Point de vente
    seller = "—"
    if ticket.sold_by:
        seller = ticket.sold_by.get_full_name() or ticket.sold_by.username

    data = {
        "found": True,
        "code": ticket.code,
        "status": ticket.status,
        "status_label": dict(Ticket.Status.choices).get(ticket.status, ticket.status),
        "duration": ticket.duration,
        "duration_label": duration_label,
        "site": ticket.site.name if ticket.site else "—",
        "price": str(ticket.price_xof) if hasattr(ticket, "price_xof") else "—",
        "point_de_vente": seller,
        "synced": ticket.hotspot_synced_at.strftime("%d/%m/%Y %H:%M") if ticket.hotspot_synced_at else None,
        "sync_error": ticket.hotspot_sync_error or "",
        "profile": "—",
        "mikrotik_user": None,
        "active_session": None,
        "mac_address": ticket.mac_address or "—",
        "client_ip": ticket.client_ip or "—",
        "created_at": ticket.created_at.strftime("%d/%m/%Y %H:%M") if ticket.created_at else "—",
        "sold_at": ticket.sold_at.strftime("%d/%m/%Y %H:%M") if ticket.sold_at else "Non enregistrée",
        "first_used_at": ticket.first_used_at.strftime("%d/%m/%Y %H:%M") if ticket.first_used_at else "Non enregistrée",
        "used_at": ticket.used_at.strftime("%d/%m/%Y %H:%M") if ticket.used_at else "Non enregistrée",
        "expires_at": expires.strftime("%d/%m/%Y %H:%M") if expires else "Illimité",
        "time_consumed": time_consumed or "—",
        "time_remaining": time_remaining or "—",
        "validity_remaining": validity_remaining or "—",
        "technical_state": technical_state,
        "problems": [],
        "is_problematic": False,
    }

    try:
        data["profile"] = resolve_hotspot_profile_for_ticket(ticket)
    except Exception:
        data["profile"] = "erreur"

    device = resolve_wifi_zone_mikrotik_for_site(ticket.site) if ticket.site else None
    if device:
        try:
            from apps.core.services.routeros_client import RouterOSClient
            with RouterOSClient(device) as client:
                # Vérifier si l'utilisateur existe sur MikroTik
                users = list(client.talk(["/ip/hotspot/user/print", f"?name={code}"]))
                if users:
                    u = users[0]
                    data["mikrotik_user"] = {
                        "exists": True,
                        "profile": u.get("profile", "—"),
                        "uptime": u.get("uptime", "—"),
                        "disabled": u.get("disabled", "false"),
                    }
                    data["mikrotik_user_id"] = u.get(".id", "")
                else:
                    data["mikrotik_user"] = {"exists": False}
                    if ticket.status == "available":
                        data["problems"].append("Ticket disponible mais absent du MikroTik")

                # Vérifier session active
                actives = list(client.talk(["/ip/hotspot/active/print", f"?user={code}"]))
                if actives:
                    a = actives[0]
                    bytes_in = int(a.get("bytes-in", "0") or "0")
                    bytes_out = int(a.get("bytes-out", "0") or "0")
                    total_bytes = bytes_in + bytes_out
                    if total_bytes >= 1073741824:
                        data_consumed = f"{total_bytes / 1073741824:.2f} Go"
                    elif total_bytes >= 1048576:
                        data_consumed = f"{total_bytes / 1048576:.1f} Mo"
                    elif total_bytes >= 1024:
                        data_consumed = f"{total_bytes / 1024:.0f} Ko"
                    else:
                        data_consumed = f"{total_bytes} o"
                    data["active_session"] = {
                        "address": a.get("address", "—"),
                        "mac": a.get("mac-address", "—"),
                        "uptime": a.get("uptime", "—"),
                        "session_id": a.get(".id", ""),
                    }
                    data["bytes_in"] = bytes_in
                    data["bytes_out"] = bytes_out
                    data["data_consumed"] = data_consumed
                    # Update MAC/IP from live session
                    data["mac_address"] = a.get("mac-address", data["mac_address"])
                    data["client_ip"] = a.get("address", data["client_ip"])
                    data["technical_state"] = "active"
        except Exception as e:
            data["problems"].append(f"Erreur MikroTik : {e}")

    if ticket.hotspot_sync_error:
        data["problems"].append(f"Erreur sync : {ticket.hotspot_sync_error}")

    data["is_problematic"] = len(data["problems"]) > 0
    return JsonResponse(data)


@login_required
def api_problematic_tickets(request: HttpRequest) -> JsonResponse:
    """Retourne les tickets avec erreurs de synchronisation (top 100)."""
    tickets = (
        Ticket.objects.select_related("site")
        .exclude(hotspot_sync_error="")
        .exclude(hotspot_sync_error__isnull=True)
        .order_by("-pk")[:100]
    )
    result = []
    for t in tickets:
        result.append({
            "id": t.pk,
            "code": t.code,
            "status": t.status,
            "duration": t.duration,
            "site": t.site.name if t.site else "—",
            "error": t.hotspot_sync_error,
        })
    return JsonResponse({"tickets": result, "count": len(result)})


# ── 15. ACTIONS TICKET (BLOQUER / BANNIR / DECONNECTER) ──────────────────────

from django.views.decorators.http import require_POST as _require_POST


@login_required
@_require_POST
def api_ticket_block(request: HttpRequest, code: str) -> JsonResponse:
    """Désactive un utilisateur hotspot sur MikroTik (bloque l\'accès sans supprimer)."""
    ticket = Ticket.objects.select_related("site").filter(code=code).first()
    if not ticket:
        return JsonResponse({"ok": False, "error": "Ticket introuvable"})

    from .router_control import resolve_wifi_zone_mikrotik_for_site
    device = resolve_wifi_zone_mikrotik_for_site(ticket.site) if ticket.site else None
    if not device:
        return JsonResponse({"ok": False, "error": "Aucun routeur MikroTik associé"})

    try:
        from apps.core.services.routeros_client import RouterOSClient
        with RouterOSClient(device) as client:
            users = list(client.talk(["/ip/hotspot/user/print", f"?name={code}"]))
            if not users:
                return JsonResponse({"ok": False, "error": "Utilisateur absent du MikroTik"})
            uid = users[0].get(".id")
            client.talk(["/ip/hotspot/user/set", f"=.id={uid}", "=disabled=yes"])

            # Disconnect active session too
            actives = list(client.talk(["/ip/hotspot/active/print", f"?user={code}"]))
            for a in actives:
                aid = a.get(".id")
                if aid:
                    client.talk(["/ip/hotspot/active/remove", f"=.id={aid}"])

        return JsonResponse({"ok": True, "action": "blocked"})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)[:500]})


@login_required
@_require_POST
def api_ticket_unblock(request: HttpRequest, code: str) -> JsonResponse:
    """Réactive un utilisateur hotspot bloqué sur MikroTik."""
    ticket = Ticket.objects.select_related("site").filter(code=code).first()
    if not ticket:
        return JsonResponse({"ok": False, "error": "Ticket introuvable"})

    from .router_control import resolve_wifi_zone_mikrotik_for_site
    device = resolve_wifi_zone_mikrotik_for_site(ticket.site) if ticket.site else None
    if not device:
        return JsonResponse({"ok": False, "error": "Aucun routeur MikroTik associé"})

    try:
        from apps.core.services.routeros_client import RouterOSClient
        with RouterOSClient(device) as client:
            users = list(client.talk(["/ip/hotspot/user/print", f"?name={code}"]))
            if not users:
                return JsonResponse({"ok": False, "error": "Utilisateur absent du MikroTik"})
            uid = users[0].get(".id")
            client.talk(["/ip/hotspot/user/set", f"=.id={uid}", "=disabled=no"])
        return JsonResponse({"ok": True, "action": "unblocked"})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)[:500]})


@login_required
@_require_POST
def api_ticket_ban(request: HttpRequest, code: str) -> JsonResponse:
    """Bannit un ticket : supprime l\'utilisateur du MikroTik et marque le ticket expiré."""
    ticket = Ticket.objects.select_related("site").filter(code=code).first()
    if not ticket:
        return JsonResponse({"ok": False, "error": "Ticket introuvable"})

    from .router_control import resolve_wifi_zone_mikrotik_for_site
    device = resolve_wifi_zone_mikrotik_for_site(ticket.site) if ticket.site else None
    if not device:
        return JsonResponse({"ok": False, "error": "Aucun routeur MikroTik associé"})

    try:
        from apps.core.services.routeros_client import RouterOSClient
        with RouterOSClient(device) as client:
            # Disconnect active sessions
            actives = list(client.talk(["/ip/hotspot/active/print", f"?user={code}"]))
            for a in actives:
                aid = a.get(".id")
                if aid:
                    client.talk(["/ip/hotspot/active/remove", f"=.id={aid}"])

            # Remove user from MikroTik
            users = list(client.talk(["/ip/hotspot/user/print", f"?name={code}"]))
            for u in users:
                uid = u.get(".id")
                if uid:
                    client.talk(["/ip/hotspot/user/remove", f"=.id={uid}"])

        # Mark ticket as expired in Django
        ticket.status = Ticket.Status.EXPIRED
        ticket.hotspot_synced_at = None
        ticket.hotspot_sync_error = "Banni manuellement"
        ticket.save()

        return JsonResponse({"ok": True, "action": "banned"})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)[:500]})


@login_required
@_require_POST
def api_ticket_disconnect(request: HttpRequest, code: str) -> JsonResponse:
    """Déconnecte la session active sans bloquer ni bannir."""
    ticket = Ticket.objects.select_related("site").filter(code=code).first()
    if not ticket:
        return JsonResponse({"ok": False, "error": "Ticket introuvable"})

    from .router_control import resolve_wifi_zone_mikrotik_for_site
    device = resolve_wifi_zone_mikrotik_for_site(ticket.site) if ticket.site else None
    if not device:
        return JsonResponse({"ok": False, "error": "Aucun routeur MikroTik associé"})

    try:
        from apps.core.services.routeros_client import RouterOSClient
        with RouterOSClient(device) as client:
            actives = list(client.talk(["/ip/hotspot/active/print", f"?user={code}"]))
            if not actives:
                return JsonResponse({"ok": False, "error": "Aucune session active"})
            for a in actives:
                aid = a.get(".id")
                if aid:
                    client.talk(["/ip/hotspot/active/remove", f"=.id={aid}"])
        return JsonResponse({"ok": True, "action": "disconnected"})
    except Exception as e:
        return JsonResponse({"ok": False, "error": str(e)[:500]})



# ══════════════════════════════════════════════════════════════════════════════
# PAIEMENT MOBILE MONEY EN LIGNE (portail captif → CinetPay) — vues PUBLIQUES
# Aucune de ces vues n'exige d'authentification : elles sont appelées par les
# clients Wi-Fi (non connectés) et par le webhook CinetPay.
# ══════════════════════════════════════════════════════════════════════════════

def _client_ip(request: HttpRequest) -> str | None:
    xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR") or None


def _absolute_url(request: HttpRequest, path: str) -> str:
    base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    if base:
        return f"{base}{path}"
    return request.build_absolute_uri(path)


def _param(request: HttpRequest, name: str, default: str = "") -> str:
    if request.method == "POST":
        return (request.POST.get(name) or request.GET.get(name) or default).strip()
    return (request.GET.get(name) or default).strip()


def _paiement_page(*, title: str, heading: str, body_html: str, accent: str = "#24c7e8") -> HttpResponse:
    """Page de statut autonome (mobile-first), aux couleurs du portail captif."""
    from django.utils.html import escape

    html = f"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#07111f"><title>{escape(title)}</title>
<style>
:root{{color-scheme:dark}}*{{box-sizing:border-box}}
body{{margin:0;min-height:100dvh;display:grid;place-items:center;padding:20px;
 font-family:Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:#f7f9fc;
 background:radial-gradient(circle at 15% 10%,rgba(36,199,232,.10),transparent 26rem),
 radial-gradient(circle at 85% 15%,rgba(242,180,22,.09),transparent 24rem),#07111f}}
.card{{width:min(440px,100%);padding:28px 24px;background:rgba(16,28,45,.94);
 border:1px solid rgba(159,179,203,.16);border-radius:24px;
 box-shadow:0 22px 70px rgba(0,0,0,.32);text-align:center}}
.badge{{width:64px;height:64px;margin:0 auto 16px;display:grid;place-items:center;
 border-radius:50%;font-size:1.9rem;font-weight:900;color:#07111f;background:{accent}}}
h1{{margin:0 0 8px;font-size:1.35rem;letter-spacing:-.02em}}
p{{margin:0 0 14px;color:#b2c0d1;font-size:.94rem;line-height:1.5}}
.code{{margin:18px 0;padding:16px;background:#0a1524;border:1px dashed {accent};
 border-radius:14px;font-size:2rem;font-weight:900;letter-spacing:.12em;color:#fff}}
.btn{{display:block;width:100%;min-height:52px;margin-top:14px;padding:14px;
 color:#10151c;background:linear-gradient(135deg,#ffcb3f,#e59900);border:0;border-radius:13px;
 font-weight:850;font-size:1rem;text-decoration:none;cursor:pointer}}
.muted{{color:#9aabc0;font-size:.8rem;margin-top:16px}}
.spin{{width:52px;height:52px;margin:0 auto 16px;border-radius:50%;
 border:5px solid rgba(255,255,255,.14);border-top-color:{accent};animation:s 1s linear infinite}}
@keyframes s{{to{{transform:rotate(360deg)}}}}
</style></head><body><div class="card">{body_html}</div></body></html>"""
    return HttpResponse(html)


@csrf_exempt
def wifi_acheter(request: HttpRequest) -> HttpResponse:
    """Point d'entrée d'achat depuis le portail captif : crée la transaction et
    redirige le client vers le guichet CinetPay. Fonctionne pour TOUTES les zones
    grâce au paramètre `site_code` (le code du Site, ex. SAABA) fourni par le
    login.html du routeur.
    """
    from django.utils.html import escape
    from .models import Ticket, WifiPurchase
    from .services import purchase as purchase_svc
    from .services.payments.cinetpay import CinetPayError, is_configured

    site_code = _param(request, "site_code")
    duration = _param(request, "plan") or _param(request, "duration")
    provider = _param(request, "provider", "unknown")
    phone = _param(request, "phone")
    mac = _param(request, "mac")
    ip = _param(request, "ip") or _client_ip(request)
    login_url = _param(request, "login_url")
    destination = _param(request, "destination")

    def erreur(message: str) -> HttpResponse:
        retry = (
            f'<a class="btn" href="{escape(login_url)}">Retour au Wi-Fi</a>' if login_url else ""
        )
        return _paiement_page(
            title="Paiement impossible",
            heading="",
            accent="#ff6b72",
            body_html=(
                '<div class="badge" style="background:#ff6b72">!</div>'
                "<h1>Paiement impossible</h1>"
                f"<p>{escape(message)}</p>{retry}"
            ),
        )

    if not is_configured():
        return erreur("Le paiement en ligne n'est pas encore activé. Contactez l'assistance.")

    site = purchase_svc.resolve_site_by_code(site_code)
    if site is None:
        return erreur(
            "Zone Wi-Fi non reconnue (site_code manquant ou inconnu). "
            "Vérifiez la configuration du portail de ce routeur."
        )

    if duration not in set(Ticket.Duration.values):
        return erreur("Forfait invalide.")

    price = purchase_svc.resolve_price(site, duration)
    if price is None or price <= 0:
        return erreur("Aucun tarif configuré pour ce forfait sur cette zone.")

    purchase = purchase_svc.create_pending_purchase(
        site=site,
        duration=duration,
        amount=price,
        provider=provider,
        phone=phone,
        mac_address=mac,
        client_ip=ip,
        login_url=login_url,
        destination_url=destination,
    )

    notify_url = _absolute_url(request, "/wifi/paiement/notify/")
    return_url = _absolute_url(request, f"/wifi/paiement/retour/?ref={purchase.reference}")
    try:
        payment_url = purchase_svc.start_checkout(
            purchase, notify_url=notify_url, return_url=return_url
        )
    except CinetPayError as exc:
        purchase_svc.mark_failed(purchase, status=WifiPurchase.Status.FAILED, reason=str(exc))
        return erreur(f"Ouverture du paiement impossible : {exc}")

    return redirect(payment_url)


@csrf_exempt
def wifi_paiement_notify(request: HttpRequest) -> HttpResponse:
    """Webhook CinetPay (server-to-server). On ne fait pas confiance au corps :
    on relit le statut via l'API CHECK, puis on finalise. Toujours 200 pour
    éviter les renvois inutiles."""
    from .models import WifiPurchase
    from .services import purchase as purchase_svc

    ref = (
        request.POST.get("cpm_trans_id")
        or request.POST.get("transaction_id")
        or request.GET.get("cpm_trans_id")
        or request.GET.get("transaction_id")
        or ""
    ).strip()
    if not ref:
        return HttpResponse("missing transaction_id", status=200)

    purchase = WifiPurchase.objects.filter(reference=ref).first()
    if purchase is None:
        return HttpResponse("unknown transaction", status=200)

    try:
        purchase_svc.refresh_from_cinetpay(purchase)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Webhook CinetPay : échec ref=%s", ref)
        return HttpResponse("error", status=200)

    return HttpResponse("OK", status=200)


def wifi_paiement_statut(request: HttpRequest) -> JsonResponse:
    """Statut JSON d'une transaction (interrogé par la page de retour).
    Fait avancer l'état en interrogeant CinetPay tant que non finalisé."""
    from .models import WifiPurchase
    from .services import purchase as purchase_svc

    ref = (request.GET.get("ref") or "").strip()
    purchase = WifiPurchase.objects.filter(reference=ref).select_related("ticket").first()
    if purchase is None:
        return JsonResponse({"ok": False, "error": "unknown"}, status=404)

    if not purchase.is_final:
        try:
            purchase_svc.refresh_from_cinetpay(purchase)
            purchase.refresh_from_db()
        except Exception:
            pass

    code = purchase.ticket.code if (purchase.status == WifiPurchase.Status.SUCCESS and purchase.ticket_id) else ""
    synced = bool(purchase.ticket and purchase.ticket.hotspot_synced_at) if purchase.ticket_id else False
    return JsonResponse({
        "ok": True,
        "status": purchase.status,
        "code": code,
        "synced": synced,
    })


@csrf_exempt
def wifi_paiement_retour(request: HttpRequest) -> HttpResponse:
    """Page de retour après le guichet CinetPay : affiche le code du ticket
    (succès), une attente auto-rafraîchie (en cours) ou un message d'échec."""
    from django.utils.html import escape
    from .models import WifiPurchase
    from .services import purchase as purchase_svc

    ref = (request.GET.get("ref") or request.POST.get("cpm_trans_id") or "").strip()
    purchase = WifiPurchase.objects.filter(reference=ref).select_related("ticket", "site").first()
    if purchase is None:
        return _paiement_page(
            title="Transaction introuvable", heading="", accent="#ff6b72",
            body_html='<div class="badge" style="background:#ff6b72">!</div>'
                      "<h1>Transaction introuvable</h1><p>Référence inconnue.</p>",
        )

    if not purchase.is_final:
        try:
            purchase_svc.refresh_from_cinetpay(purchase)
            purchase.refresh_from_db()
        except Exception:
            pass

    login_url = purchase.login_url or ""
    statut_url = _absolute_url(request, f"/wifi/paiement/statut/?ref={escape(ref)}")

    if purchase.status == WifiPurchase.Status.SUCCESS and purchase.ticket_id:
        code = purchase.ticket.code
        connect_btn = (
            f'<a class="btn" href="{escape(login_url)}">Se connecter au Wi-Fi</a>'
            if login_url else ""
        )
        sync_note = "" if purchase.ticket.hotspot_synced_at else (
            '<p class="muted">Activation du code sur le réseau en cours '
            "(quelques secondes). Réessayez la connexion si besoin.</p>"
        )
        celebration = _maybe_bonus_celebration(purchase, login_url)
        return _paiement_page(
            title="Paiement réussi",
            heading="",
            accent="#31d58b",
            body_html=(
                '<div class="badge" style="background:#31d58b">✓</div>'
                "<h1>Paiement réussi</h1>"
                "<p>Voici votre code de connexion Wi-Fi. Notez-le.</p>"
                f'<div class="code">{escape(code)}</div>'
                f"{connect_btn}{sync_note}{celebration}"
            ),
        )

    if purchase.status in {WifiPurchase.Status.FAILED, WifiPurchase.Status.CANCELLED, WifiPurchase.Status.EXPIRED}:
        retry = f'<a class="btn" href="{escape(login_url)}">Réessayer</a>' if login_url else ""
        return _paiement_page(
            title="Paiement non abouti", heading="", accent="#ff6b72",
            body_html=('<div class="badge" style="background:#ff6b72">✕</div>'
                       "<h1>Paiement non abouti</h1>"
                       f"<p>{escape(purchase.error_message or 'Le paiement n’a pas été confirmé.')}</p>{retry}"),
        )

    # En attente : auto-rafraîchissement via polling JSON.
    poll = f"""
<div class="spin"></div><h1>Paiement en cours…</h1>
<p>Validez le paiement sur votre téléphone. Cette page se met à jour automatiquement.</p>
<p class="muted">Ne fermez pas cette page.</p>
<script>
(function(){{
  var url="{statut_url}";
  function tick(){{
    fetch(url,{{cache:"no-store"}}).then(function(r){{return r.json();}}).then(function(d){{
      if(d && (d.status==="success"||d.status==="failed"||d.status==="cancelled"||d.status==="expired")){{
        window.location.reload();
      }}
    }}).catch(function(){{}});
  }}
  setInterval(tick,4000);setTimeout(tick,1500);
}})();
</script>"""
    return _paiement_page(title="Paiement en cours", heading="", accent="#24c7e8", body_html=poll)


# ── Bonus fidélité : animation de félicitations (écran + son) ──────────────────

def _celebration_html(bonus_code: str, duration_label: str, login_url: str = "") -> str:
    """Bloc autonome (bouton cadeau → overlay confettis + jingle + code).

    Le son et l'animation se déclenchent au TAP (compatible mini-navigateurs de
    portail captif et politiques d'autoplay). Jingle généré via Web Audio :
    aucun fichier audio, hors-ligne, libre de droits.
    """
    from django.utils.html import escape

    code = escape(bonus_code)
    dur = escape(duration_label or "")
    connect = (
        f'<a class="wzc-btn" href="{escape(login_url)}">Se connecter avec mon cadeau →</a>'
        if login_url else ""
    )
    block = r"""
<style>
#wzc-gift{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);z-index:10000;
 padding:14px 22px;border:0;border-radius:999px;cursor:pointer;color:#3a2600;
 font:800 1rem Inter,system-ui,sans-serif;background:linear-gradient(135deg,#ffcb3f,#f2b416);
 box-shadow:0 12px 34px rgba(242,180,22,.5);animation:wzc-pulse 1.4s ease-in-out infinite}
@keyframes wzc-pulse{0%,100%{transform:translateX(-50%) scale(1)}50%{transform:translateX(-50%) scale(1.06)}}
#wzc-ovl{position:fixed;inset:0;z-index:10001;display:none;place-items:center;padding:20px;
 background:rgba(4,10,20,.86);backdrop-filter:blur(4px)}
#wzc-ovl.on{display:grid}
#wzc-cv{position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:10002}
.wzc-card{position:relative;z-index:10003;width:min(430px,100%);text-align:center;padding:30px 24px;
 color:#fff;background:linear-gradient(160deg,#12233b,#0b1626);border:1px solid rgba(242,180,22,.4);
 border-radius:26px;box-shadow:0 30px 80px rgba(0,0,0,.5)}
.wzc-emo{font-size:3.2rem;line-height:1;animation:wzc-pop .6s ease}
@keyframes wzc-pop{0%{transform:scale(0)}70%{transform:scale(1.25)}100%{transform:scale(1)}}
.wzc-card h2{margin:10px 0 4px;font-size:1.5rem;color:#ffcb3f}
.wzc-card p{margin:0 0 8px;color:#cfe0f0;font-size:.95rem}
.wzc-code{margin:16px 0;padding:16px;background:#0a1524;border:1px dashed #ffcb3f;border-radius:14px;
 font-size:2rem;font-weight:900;letter-spacing:.12em;color:#fff}
.wzc-btn{display:block;width:100%;min-height:50px;margin-top:12px;padding:13px;border:0;border-radius:13px;
 cursor:pointer;text-decoration:none;color:#10151c;font:850 1rem Inter,system-ui,sans-serif;
 background:linear-gradient(135deg,#ffcb3f,#e59900)}
.wzc-close{margin-top:10px;background:transparent;border:0;color:#9aabc0;cursor:pointer;font-size:.85rem;text-decoration:underline}
</style>
<button id="wzc-gift" type="button">🎁 Ouvrir mon cadeau</button>
<div id="wzc-ovl" role="dialog" aria-modal="true" aria-label="Cadeau fidélité">
  <canvas id="wzc-cv"></canvas>
  <div class="wzc-card">
    <div class="wzc-emo">🎉</div>
    <h2>Félicitations !</h2>
    <p>Merci de votre fidélité 🙏</p>
    <p>Vous avez gagné un ticket <b>__DUR__</b> offert. Voici votre code cadeau :</p>
    <div class="wzc-code">__CODE__</div>
    __CONNECT__
    <button class="wzc-close" type="button" onclick="document.getElementById('wzc-ovl').classList.remove('on')">Fermer</button>
  </div>
</div>
<script>
(function(){
  var gift=document.getElementById("wzc-gift"), ovl=document.getElementById("wzc-ovl");
  if(!gift||!ovl) return;
  function jingle(){try{var C=window.AudioContext||window.webkitAudioContext;if(!C)return;
    var x=new C(),n=x.currentTime,f=[523.25,659.25,783.99,1046.5];
    f.forEach(function(hz,i){var o=x.createOscillator(),g=x.createGain();o.type="triangle";o.frequency.value=hz;
      var t=n+i*0.12;g.gain.setValueAtTime(0.0001,t);g.gain.exponentialRampToValueAtTime(0.25,t+0.03);
      g.gain.exponentialRampToValueAtTime(0.0001,t+0.38);o.connect(g);g.connect(x.destination);o.start(t);o.stop(t+0.42);});
  }catch(e){}}
  function confetti(){var cv=document.getElementById("wzc-cv");if(!cv)return;var c=cv.getContext("2d");
    var W=cv.width=window.innerWidth,H=cv.height=window.innerHeight;
    var col=["#f2b416","#24c7e8","#31d58b","#ff6b72","#ffcb3f","#ffffff"],ps=[];
    for(var i=0;i<140;i++)ps.push({x:Math.random()*W,y:-Math.random()*H,r:4+Math.random()*6,
      c:col[i%col.length],v:2+Math.random()*4,a:Math.random()*6.28,s:(Math.random()-0.5)*0.25});
    var t0=Date.now();(function loop(){c.clearRect(0,0,W,H);
      ps.forEach(function(p){p.y+=p.v;p.a+=p.s;p.x+=Math.sin(p.a);c.save();c.translate(p.x,p.y);c.rotate(p.a);
        c.fillStyle=p.c;c.fillRect(-p.r/2,-p.r/2,p.r,p.r*0.62);c.restore();});
      if(Date.now()-t0<4800)requestAnimationFrame(loop);else c.clearRect(0,0,W,H);})();}
  gift.addEventListener("click",function(){ovl.classList.add("on");gift.style.display="none";jingle();confetti();});
})();
</script>
"""
    return block.replace("__CODE__", code).replace("__DUR__", dur).replace("__CONNECT__", connect)


def _maybe_bonus_celebration(purchase, login_url: str = "") -> str:
    """Renvoie le bloc de célébration si l'achat a déclenché un bonus non encore annoncé."""
    from .models import LoyaltyPurchaseEvent

    if not purchase.ticket_id:
        return ""
    ev = (
        LoyaltyPurchaseEvent.objects.select_related("bonus_ticket")
        .filter(
            source_ticket_id=purchase.ticket_id,
            bonus_ticket__isnull=False,
            client_celebrated_at__isnull=True,
        )
        .first()
    )
    if ev is None:
        return ""
    LoyaltyPurchaseEvent.objects.filter(pk=ev.pk).update(client_celebrated_at=timezone.now())
    return _celebration_html(ev.bonus_ticket.code, ev.bonus_ticket.get_duration_display(), login_url)


def wifi_bonus_check(request: HttpRequest) -> JsonResponse:
    """Le portail captif interroge : « cet appareil a-t-il un ticket bonus à fêter ? »

    GET ?mac=..&site_code=..                → {has_bonus, code, duration_label}
    GET ?mac=..&site_code=..&code=..&ack=1  → marque le bonus comme annoncé.
    Sert les tickets bonus gagnés par un client à ticket PHYSIQUE comme en ligne.
    En-tête CORS ouvert : appelé par le portail servi depuis le routeur (autre origine),
    la réponse ne contient qu'un code de ticket bonus lié à une MAC (non sensible).
    """
    from .models import LoyaltyPurchaseEvent
    from .router_control import normalize_mac
    from .services import purchase as purchase_svc

    def _json(payload):
        resp = JsonResponse(payload)
        resp["Access-Control-Allow-Origin"] = "*"
        resp["Cache-Control"] = "no-store"
        return resp

    site = purchase_svc.resolve_site_by_code(request.GET.get("site_code", ""))
    try:
        mac = normalize_mac(request.GET.get("mac", "") or "")
    except ValueError:
        mac = ""
    if site is None or not mac:
        return _json({"has_bonus": False})

    base = LoyaltyPurchaseEvent.objects.select_related("bonus_ticket").filter(
        progress__site=site,
        progress__mac_address=mac,
        bonus_ticket__isnull=False,
        client_celebrated_at__isnull=True,
    )

    code = (request.GET.get("code") or "").strip()
    if request.GET.get("ack") and code:
        ev = base.filter(bonus_ticket__code=code).first()
        if ev is not None:
            LoyaltyPurchaseEvent.objects.filter(pk=ev.pk).update(client_celebrated_at=timezone.now())
        return _json({"ok": True})

    ev = base.order_by("created_at").first()
    if ev is None:
        return _json({"has_bonus": False})
    return _json({
        "has_bonus": True,
        "code": ev.bonus_ticket.code,
        "duration_label": ev.bonus_ticket.get_duration_display(),
    })
