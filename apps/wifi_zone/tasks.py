"""Tâches planifiées django-q2 pour l'app wifi_zone."""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

logger = logging.getLogger(__name__)


def capture_hotspot_data_usage():
    """Relève la consommation data (octets cumulés) de chaque utilisateur hotspot
    sur tous les MikroTik et l'enregistre sur la TicketConsommation correspondante.
    On garde le maximum pour éviter les régressions de compteur (reset / reconnexion).
    """
    from django.utils import timezone
    from apps.core.models import Site
    from apps.wifi_zone.models import TicketConsommation
    from apps.wifi_zone.router_control import (
        resolve_wifi_zone_mikrotik_for_site,
        fetch_mikrotik_hotspot_all_users,
    )

    now = timezone.now()
    devices = {}
    for site in Site.objects.all():
        d = resolve_wifi_zone_mikrotik_for_site(site)
        if d is not None and d.pk not in devices:
            devices[d.pk] = d

    total = 0
    for device in devices.values():
        updates = {}
        for u in fetch_mikrotik_hotspot_all_users(device):
            name = (u.get("name") or "").strip()
            if not name:
                continue
            try:
                bi = int(u.get("bytes-in", 0) or 0)
                bo = int(u.get("bytes-out", 0) or 0)
            except (TypeError, ValueError):
                continue
            if bi or bo:
                updates[name] = (bi, bo)
        if not updates:
            continue
        for c in TicketConsommation.objects.filter(code__in=list(updates.keys())):
            bi, bo = updates[c.code]
            new_in = max(int(c.bytes_in or 0), bi)
            new_out = max(int(c.bytes_out or 0), bo)
            if new_in != int(c.bytes_in or 0) or new_out != int(c.bytes_out or 0):
                c.bytes_in = new_in
                c.bytes_out = new_out
                c.data_synced_at = now
                c.save(update_fields=["bytes_in", "bytes_out", "data_synced_at"])
                total += 1
    logger.info("capture_hotspot_data_usage : %d ticket(s) mis à jour.", total)
    return total


def expire_activated_tickets():
    """Tâche planifiée : passe à « Expiré » les tickets Wi-Fi Zone dont la validité
    calendaire est écoulée (à partir de leur activation) et déclenche le retrait
    de l'utilisateur hotspot sur le MikroTik. Les tickets « Illimité » sont ignorés.
    Capture d'abord la data des utilisateurs (valeur finale avant retrait).
    """
    from apps.wifi_zone.services.ticket_activation import expire_due_tickets

    try:
        capture_hotspot_data_usage()
    except Exception:
        logger.exception("capture_hotspot_data_usage avant expiration")

    n = expire_due_tickets()
    logger.info("expire_activated_tickets : %d ticket(s) expiré(s).", n)
    return n


def sync_mikrotik_hotspot():
    from django.core.management import call_command

    logger.info("Synchronisation hotspot MikroTik…")
    call_command("sync_mikrotik_hotspot")
    logger.info("Synchronisation hotspot MikroTik terminée.")


def auto_kick_expired_subscribers():
    """
    Tâche horaire : détecte les abonnés expirés (statut actif/nouveau), tente
    le kick airOS via SSH, met le statut à 'suspendu' et envoie le WhatsApp.
    """
    from apps.core.models import NetworkDevice
    from apps.monitoring.services.ubiquiti_ssh_monitor import kick_station
    from apps.notifications.whatsapp import WhatsAppService, msg_suspension
    from apps.wifi_zone.models import WiFiSimpleSubscriber
    from django.utils import timezone

    now = timezone.now()
    expired = list(
        WiFiSimpleSubscriber.objects.filter(
            expires_at__lt=now,
            status__in=["actif", "nouveau"],
            is_active=True,
        ).select_related("cpe_device__parent_mikrotik", "plan", "site")
    )

    if not expired:
        logger.info("auto_kick_expired_subscribers : aucun abonné expiré.")
        return

    svc = WhatsAppService()
    kicked = 0

    for sub in expired:
        # Kick airOS : tente via les antennes Ubiquiti associées au MikroTik du CPE
        if sub.mac_address and sub.cpe_device:
            dev = sub.cpe_device
            if dev.vendor == "ubiquiti" and dev.ssh_forward_port:
                antennas = [dev]
            else:
                antennas = list(
                    NetworkDevice.objects.filter(
                        parent_mikrotik=dev,
                        vendor="ubiquiti",
                        is_active=True,
                        ssh_forward_port__isnull=False,
                    )
                )
            for ant in antennas:
                result = kick_station(ant, sub.mac_address)
                if result["ok"]:
                    kicked += 1
                    break
                logger.warning(
                    "auto_kick %s sur %s : %s",
                    sub.mac_address, ant, result.get("error"),
                )

        sub.status = WiFiSimpleSubscriber.Status.SUSPENDU
        sub.save(update_fields=["status", "updated_at"])

        expires_str = sub.expires_at.strftime("%d/%m/%Y")
        prix = f"{int(sub.plan.price_xof)} XOF" if sub.plan else "—"
        msg = msg_suspension(sub.full_name, expires_str, prix)
        tenant_id = sub.site.tenant_id if sub.site else None
        ok, err = svc.send(sub.effective_whatsapp_phone, msg, tenant_id=tenant_id)
        if not ok:
            logger.warning("WhatsApp suspension %s : %s", sub, err)

    logger.info(
        "auto_kick_expired_subscribers : %d expirés traités, %d kicks réussis.",
        len(expired), kicked,
    )


def check_payment_alerts():
    """
    Tâche quotidienne (8h) : envoie les rappels de paiement WhatsApp J-2 et J-1.
    """
    from apps.notifications.whatsapp import WhatsAppService, msg_rappel_j1, msg_rappel_j2
    from apps.wifi_zone.models import WiFiSimpleSubscriber
    from django.utils import timezone

    today = timezone.now().date()

    j1_start = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min))
    j1_end   = timezone.make_aware(datetime.combine(today + timedelta(days=2), time.min))
    j2_start = timezone.make_aware(datetime.combine(today + timedelta(days=2), time.min))
    j2_end   = timezone.make_aware(datetime.combine(today + timedelta(days=3), time.min))

    svc = WhatsAppService()
    sent_j1 = sent_j2 = 0

    for sub in WiFiSimpleSubscriber.objects.filter(
        expires_at__gte=j1_start,
        expires_at__lt=j1_end,
        status="actif",
        is_active=True,
    ).select_related("plan", "site"):
        prix = f"{int(sub.plan.price_xof)} XOF" if sub.plan else "—"
        msg = msg_rappel_j1(sub.full_name, sub.expires_at.strftime("%d/%m/%Y"), prix)
        tenant_id = sub.site.tenant_id if sub.site else None
        svc.send(sub.effective_whatsapp_phone, msg, tenant_id=tenant_id)
        sent_j1 += 1

    for sub in WiFiSimpleSubscriber.objects.filter(
        expires_at__gte=j2_start,
        expires_at__lt=j2_end,
        status="actif",
        is_active=True,
    ).select_related("plan", "site"):
        prix = f"{int(sub.plan.price_xof)} XOF" if sub.plan else "—"
        plan_name = sub.plan.name if sub.plan else "—"
        msg = msg_rappel_j2(sub.full_name, sub.expires_at.strftime("%d/%m/%Y"), plan_name, prix)
        tenant_id = sub.site.tenant_id if sub.site else None
        svc.send(sub.effective_whatsapp_phone, msg, tenant_id=tenant_id)
        sent_j2 += 1

    logger.info(
        "check_payment_alerts : J-1=%d envoyés, J-2=%d envoyés.", sent_j1, sent_j2
    )


def check_revendeur_stock():
    """
    Tâche quotidienne : alerte chaque revendeur (WhatsApp) dont le stock de tickets
    DISPONIBLES est tombé au niveau du seuil, et prévient l'admin.
    Seuil configurable via REVENDEUR_STOCK_ALERTE_SEUIL (défaut : 10).
    """
    from django.conf import settings
    from django.db.models import Q
    from apps.accounts.models import User
    from apps.wifi_zone.models import Ticket
    from apps.notifications.whatsapp import WhatsAppService, send_admin_alert

    seuil = int(getattr(settings, "REVENDEUR_STOCK_ALERTE_SEUIL", 10))
    svc = WhatsAppService()

    revendeurs = User.objects.filter(role=User.Role.REVENDEUR, is_active=True)
    alertes = 0
    for rev in revendeurs.select_related("tenant"):
        prefix = (getattr(rev, "ticket_prefix", "") or "").strip().upper()
        owner = Q(sold_by=rev)
        if prefix:
            owner |= Q(code__startswith=prefix)
        owned = Ticket.objects.filter(owner)
        tid = getattr(rev, "tenant_id", None)
        if tid:
            owned = owned.filter(site__tenant_id=tid)
        restants = owned.filter(status=Ticket.Status.AVAILABLE, sold_at__isnull=True).count()
        if restants > seuil:
            continue

        nom = rev.get_full_name() or rev.username
        phone = (getattr(rev, "phone", "") or "").strip()
        if phone:
            msg = (
                f"Bonjour {nom}, il vous reste seulement *{restants} ticket(s)* en stock. "
                f"Pensez à générer un nouveau lot pour éviter la rupture."
            )
            svc.send(phone, msg, tenant_id=tid)
        send_admin_alert(
            f"⚠ Stock bas revendeur : {nom} — {restants} ticket(s) restant(s) (seuil {seuil})."
        )
        alertes += 1
        logger.info("check_revendeur_stock : %s stock=%d ≤ seuil=%d — alerté", nom, restants, seuil)

    logger.info("check_revendeur_stock terminé : %d alerte(s) envoyée(s).", alertes)
