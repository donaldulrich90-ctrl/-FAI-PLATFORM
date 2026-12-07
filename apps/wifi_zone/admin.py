from django.contrib import admin, messages
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html

from apps.tenants.admin_mixins import TenantScopedFKAdminMixin, TenantScopedSiteFKAdminMixin

from .models import (
    LoyaltyProgress,
    LoyaltyPurchaseEvent,
    PlanAbonnement,
    Ticket,
    TicketConsommation,
    WifiTicketBatch,
    WiFiSimpleSubscriber,
)


@admin.register(LoyaltyProgress)
class LoyaltyProgressAdmin(admin.ModelAdmin):
    list_display = (
        "mac_address", "duration", "plan_price_xof", "paid_count", "bonus_count", "site", "updated_at"
    )
    list_filter = ("duration", "site")
    search_fields = ("mac_address",)
    readonly_fields = (
        "tenant", "site", "mac_address", "duration", "plan_price_xof",
        "paid_count", "bonus_count", "created_at", "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(LoyaltyPurchaseEvent)
class LoyaltyPurchaseEventAdmin(admin.ModelAdmin):
    list_display = ("source_ticket", "payment_method", "bonus_ticket", "progress", "created_at")
    list_filter = ("payment_method", "created_at")
    search_fields = ("source_ticket__code", "bonus_ticket__code", "progress__mac_address")
    readonly_fields = ("progress", "source_ticket", "payment_method", "bonus_ticket", "created_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlanAbonnement)
class PlanAbonnementAdmin(TenantScopedFKAdminMixin, admin.ModelAdmin):
    list_display = ("name", "speed_mbps", "upload_mbps", "price_xof", "profil_mikrotik", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "profil_mikrotik")
    list_editable = ("is_active",)
    fieldsets = (
        (None, {"fields": ("tenant", "name", "is_active")}),
        ("Débit", {"fields": ("speed_mbps", "upload_mbps")}),
        ("Tarif & MikroTik", {"fields": ("price_xof", "profil_mikrotik")}),
        ("Notes", {"fields": ("description",)}),
    )


@admin.register(WifiTicketBatch)
class WifiTicketBatchAdmin(TenantScopedFKAdminMixin, TenantScopedSiteFKAdminMixin, admin.ModelAdmin):
    list_display = ("label", "site", "duration", "quantity", "unit_price_xof", "created_at", "created_by", "imprimer_pdf")
    list_filter = ("site", "duration")
    actions = ["supprimer_lots_tickets_mikrotik"]

    @admin.action(description="🗑️ Supprimer les lots sélectionnés + leurs tickets (et MikroTik)")
    def supprimer_lots_tickets_mikrotik(self, request, queryset):
        """Supprime les lots cochés, leurs tickets en base, et retire les
        utilisateurs Hotspot correspondants sur le MikroTik. Page de
        confirmation intermédiaire car l'action est irréversible."""
        if request.POST.get("confirmer_suppression") != "oui":
            batches = list(queryset)
            total_tickets = Ticket.objects.filter(batch__in=batches).count()
            context = {
                **self.admin_site.each_context(request),
                "title": "Confirmer la suppression des lots de tickets",
                "batches": batches,
                "total_tickets": total_tickets,
                "opts": self.model._meta,
            }
            return TemplateResponse(
                request, "admin/wifi_zone/confirm_delete_batches.html", context
            )

        from apps.wifi_zone.router_control import (
            remove_wifi_zone_hotspot_for_ticket,
        )

        nb_lots = nb_tickets = mk_ok = mk_fail = nb_proteges = 0
        for batch in queryset:
            tickets = list(batch.tickets.all())
            proteges = set(
                LoyaltyPurchaseEvent.objects.filter(source_ticket__in=tickets)
                .values_list("source_ticket_id", flat=True)
            )
            a_supprimer = [t for t in tickets if t.pk not in proteges]
            for t in a_supprimer:
                try:
                    ok, _err = remove_wifi_zone_hotspot_for_ticket(
                        t, performed_by=request.user
                    )
                    if ok:
                        mk_ok += 1
                    else:
                        mk_fail += 1
                except Exception:
                    mk_fail += 1
            nb_tickets += len(a_supprimer)
            nb_proteges += len(proteges)
            batch.tickets.exclude(pk__in=proteges).delete()
            batch.delete()
            nb_lots += 1

        self.message_user(
            request,
            f"{nb_lots} lot(s) et {nb_tickets} ticket(s) supprimés. "
            f"MikroTik : {mk_ok} utilisateur(s) retiré(s), "
            f"{mk_fail} échec(s) ou hors ligne."
            + (f" {nb_proteges} ticket(s) conservé(s) (bonus fidélité)." if nb_proteges else ""),
            level=messages.WARNING if (mk_fail or nb_proteges) else messages.SUCCESS,
        )

    @admin.display(description="Imprimer")
    def imprimer_pdf(self, obj):
        url = reverse("wifi_zone:print_batch_pdf", args=[obj.pk])
        return format_html('<a href="{}" target="_blank" style="color:#10b981">📄 PDF</a>', url)


@admin.register(Ticket)
class TicketAdmin(TenantScopedFKAdminMixin, TenantScopedSiteFKAdminMixin, admin.ModelAdmin):
    list_display = (
        "code",
        "duration",
        "price_xof",
        "is_used",
        "status",
        "site",
        "sold_by",
        "hotspot_synced_at",
        "commission_amount_xof",
        "net_to_isp_xof",
        "created_at",
    )
    list_filter = ("status", "is_used", "duration", "site")
    search_fields = ("code",)
    actions = ["supprimer_tickets_selection", "supprimer_tickets_total"]
    readonly_fields = (
        "code",
        "created_at",
        "updated_at",
        "hotspot_synced_at",
        "hotspot_sync_error",
        "expiration_calendaire",
    )

    @admin.action(description="🗑️ Supprimer les tickets sélectionnés (+ MikroTik)")
    def supprimer_tickets_selection(self, request, queryset):
        """Supprime les tickets cochés (utilisés ou non), en base et sur le
        MikroTik. Astuce : filtrer d'abord par « Utilisé » (Oui / Non) pour
        cibler les tickets utilisés ou non, puis tout sélectionner."""
        if request.POST.get("confirmer_suppression") != "oui":
            tickets = list(queryset)
            nb_used = sum(1 for t in tickets if t.is_used)
            context = {
                **self.admin_site.each_context(request),
                "title": "Confirmer la suppression des tickets",
                "tickets": tickets,
                "nb_total": len(tickets),
                "nb_used": nb_used,
                "nb_unused": len(tickets) - nb_used,
                "opts": self.model._meta,
            }
            return TemplateResponse(
                request, "admin/wifi_zone/confirm_delete_tickets.html", context
            )

        from apps.wifi_zone.router_control import (
            remove_wifi_zone_hotspot_for_ticket,
        )

        # Certains tickets sont protégés : ils ont déclenché un bonus fidélité
        # (LoyaltyPurchaseEvent.source_ticket, on_delete=PROTECT). On les épargne
        # pour ne pas détruire l'historique fidélité, et on supprime le reste.
        proteges = set(
            LoyaltyPurchaseEvent.objects.filter(source_ticket__in=queryset)
            .values_list("source_ticket_id", flat=True)
        )
        a_supprimer = queryset.exclude(pk__in=proteges)

        nb = mk_ok = mk_fail = 0
        for t in list(a_supprimer):
            try:
                ok, _err = remove_wifi_zone_hotspot_for_ticket(
                    t, performed_by=request.user
                )
                if ok:
                    mk_ok += 1
                else:
                    mk_fail += 1
            except Exception:
                mk_fail += 1
            nb += 1
        a_supprimer.delete()
        extra = (
            f" {len(proteges)} ticket(s) conservé(s) car liés à un bonus fidélité."
            if proteges else ""
        )
        self.message_user(
            request,
            f"{nb} ticket(s) supprimés. "
            f"MikroTik : {mk_ok} retiré(s), {mk_fail} échec(s) ou hors ligne." + extra,
            level=messages.WARNING if (mk_fail or proteges) else messages.SUCCESS,
        )

    @admin.action(description="🗑️❗ Supprimer les tickets + leur historique fidélité (TOUT)")
    def supprimer_tickets_total(self, request, queryset):
        """Supprime les tickets cochés ET les événements fidélité qui les
        protègent (perte de l'historique de bonus). Page de confirmation."""
        from django.db.models import Q
        if request.POST.get("confirmer_total") != "oui":
            tickets = list(queryset)
            nb_used = sum(1 for t in tickets if t.is_used)
            nb_loyalty = LoyaltyPurchaseEvent.objects.filter(
                source_ticket__in=queryset
            ).count()
            context = {
                **self.admin_site.each_context(request),
                "title": "Confirmer la suppression TOTALE des tickets",
                "tickets": tickets,
                "nb_total": len(tickets),
                "nb_used": nb_used,
                "nb_unused": len(tickets) - nb_used,
                "nb_loyalty": nb_loyalty,
                "opts": self.model._meta,
            }
            return TemplateResponse(
                request, "admin/wifi_zone/confirm_delete_tickets_total.html", context
            )

        from apps.wifi_zone.router_control import (
            remove_wifi_zone_hotspot_for_ticket,
        )

        ids = list(queryset.values_list("pk", flat=True))
        nb_loyalty = LoyaltyPurchaseEvent.objects.filter(
            Q(source_ticket_id__in=ids) | Q(bonus_ticket_id__in=ids)
        ).count()
        LoyaltyPurchaseEvent.objects.filter(
            Q(source_ticket_id__in=ids) | Q(bonus_ticket_id__in=ids)
        ).delete()

        nb = mk_ok = mk_fail = 0
        for t in list(queryset):
            try:
                ok, _err = remove_wifi_zone_hotspot_for_ticket(
                    t, performed_by=request.user
                )
                if ok:
                    mk_ok += 1
                else:
                    mk_fail += 1
            except Exception:
                mk_fail += 1
            nb += 1
        queryset.delete()
        self.message_user(
            request,
            f"{nb} ticket(s) supprimés "
            f"(dont {nb_loyalty} événement(s) fidélité effacés). "
            f"MikroTik : {mk_ok} retiré(s), {mk_fail} échec(s) ou hors ligne.",
            level=messages.WARNING,
        )

    @admin.display(description="Expiration (calendaire)")
    def expiration_calendaire(self, obj):
        exp = obj.expires_at
        if exp is None:
            return "— (illimité ou non activé)"
        return exp.strftime("%d/%m/%Y %H:%M")


@admin.register(TicketConsommation)
class TicketConsommationAdmin(admin.ModelAdmin):
    """Archive-preuve des tickets consommés — lecture seule."""

    list_display = (
        "code",
        "duration",
        "price_xof",
        "commission_amount_xof",
        "net_to_isp_xof",
        "sold_by",
        "activated_at",
        "expires_at",
        "expired_at",
        "site",
    )
    list_filter = ("duration", "site", "activated_at")
    search_fields = ("code", "mac_address", "client_ip")
    date_hierarchy = "activated_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WiFiSimpleSubscriber)
class WiFiSimpleSubscriberAdmin(TenantScopedFKAdminMixin, TenantScopedSiteFKAdminMixin, admin.ModelAdmin):
    list_display = (
        "full_name",
        "phone",
        "mac_address",
        "plan_name",
        "plan_vitesse",
        "plan_prix",
        "status",
        "expires_at",
        "site",
        "is_payment_current",
        "mac_blocked_on_network",
    )
    list_filter = ("site", "status", "plan", "is_payment_current", "mac_blocked_on_network")
    search_fields = ("full_name", "phone", "mac_address")
    list_select_related = ("plan", "site")

    @admin.display(description="Plan", ordering="plan__name")
    def plan_name(self, obj):
        return obj.plan.name if obj.plan else "—"

    @admin.display(description="Vitesse")
    def plan_vitesse(self, obj):
        if obj.plan:
            return f"{obj.plan.speed_mbps}↓/{obj.plan.upload_mbps}↑ Mbps"
        return "—"

    @admin.display(description="Prix/mois", ordering="plan__price_xof")
    def plan_prix(self, obj):
        return f"{int(obj.plan.price_xof)} XOF" if obj.plan else "—"


# ── Paiement Mobile Money en ligne ────────────────────────────────────────────
from .models import WifiPurchase, WifiZoneTarif  # noqa: E402


@admin.register(WifiZoneTarif)
class WifiZoneTarifAdmin(admin.ModelAdmin):
    list_display = ("__str__", "site", "duration", "label", "price_xof", "is_active", "updated_at")
    list_filter = ("is_active", "duration", "site")
    list_editable = ("price_xof", "is_active")
    search_fields = ("label",)
    fieldsets = (
        (None, {"fields": ("site", "duration", "label")}),
        ("Tarif", {"fields": ("price_xof", "is_active")}),
    )


@admin.register(WifiPurchase)
class WifiPurchaseAdmin(admin.ModelAdmin):
    list_display = (
        "reference", "site", "duration", "amount_xof", "provider",
        "status", "phone", "ticket", "created_at", "paid_at",
    )
    list_filter = ("status", "provider", "site", "duration", "created_at")
    search_fields = ("reference", "phone", "mac_address", "operator_id", "ticket__code")
    date_hierarchy = "created_at"
    readonly_fields = (
        "reference", "site", "duration", "amount_xof", "provider", "phone",
        "mac_address", "client_ip", "login_url", "destination_url", "status",
        "payment_token", "payment_url", "operator_id", "ticket", "error_message",
        "raw_init", "raw_notify", "created_at", "updated_at", "paid_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
