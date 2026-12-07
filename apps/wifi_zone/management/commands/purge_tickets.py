"""
Purge ciblée de tickets Wi-Fi Zone.

Supprime des tickets par site / préfixe de code / statut, en épargnant
TOUJOURS les tickets fonctionnels (statut 'used'). Supprime aussi les
événements fidélité liés (sans toucher au compteur de fidélité du client,
ni au ticket bonus offert). Tourne côté serveur : pas de timeout web.

Exemples :
  python manage.py purge_tickets --site SAABA-1 --prefix CL            # simulation
  python manage.py purge_tickets --site SAABA-1 --prefix CL --apply    # exécution
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction


# Statuts supprimables par défaut — 'used' (fonctionnel) est volontairement exclu
DEFAULT_STATUSES = "available,sold,expired"
PROTECTED_STATUS = "used"


class Command(BaseCommand):
    help = "Supprime des tickets Wi-Fi Zone par site/préfixe/statut (épargne les 'used')."

    def add_arguments(self, parser):
        parser.add_argument("--site", required=True,
                            help="site_id (ex: SAABA-1) ou fragment du nom")
        parser.add_argument("--prefix", default="",
                            help="préfixe de code à cibler (ex: CL)")
        parser.add_argument("--statuses", default=DEFAULT_STATUSES,
                            help=f"statuts à supprimer (def: {DEFAULT_STATUSES})")
        parser.add_argument("--apply", action="store_true",
                            help="exécute réellement (sinon simulation)")

    def handle(self, *args, **o):
        from apps.core.models import Site
        from apps.wifi_zone.models import Ticket, LoyaltyPurchaseEvent
        from django.db.models import Q

        # garde-fou : jamais les tickets fonctionnels
        statuses = [s.strip() for s in o["statuses"].split(",") if s.strip()]
        statuses = [s for s in statuses if s != PROTECTED_STATUS]
        if not statuses:
            self.stderr.write("Aucun statut valide à supprimer.")
            return

        site = Site.objects.filter(site_id=o["site"]).first()
        if site is None:
            site = Site.objects.filter(name__icontains=o["site"]).first()
        if site is None:
            self.stderr.write(f"Site introuvable : {o['site']!r}")
            sites = ", ".join(Site.objects.values_list("site_id", flat=True)[:20])
            self.stderr.write(f"Sites disponibles : {sites}")
            return

        qs = Ticket.objects.filter(site=site, status__in=statuses)
        if o["prefix"]:
            qs = qs.filter(code__startswith=o["prefix"])

        total = qs.count()
        detail = {s: qs.filter(status=s).count() for s in statuses}
        nb_loyalty = LoyaltyPurchaseEvent.objects.filter(source_ticket__in=qs).count()
        used_in_scope = qs.filter(status=PROTECTED_STATUS).count()  # doit être 0

        self.stdout.write("=" * 60)
        self.stdout.write(f"Site        : {site.site_id} ({site.name})")
        self.stdout.write(f"Préfixe     : {o['prefix'] or '(tous)'}")
        self.stdout.write(f"Statuts     : {', '.join(statuses)}")
        self.stdout.write(f"Tickets ciblés : {total}")
        for s, n in detail.items():
            self.stdout.write(f"   - {s:10s} : {n}")
        self.stdout.write(f"Événements fidélité liés à effacer : {nb_loyalty}")
        self.stdout.write(f"Tickets fonctionnels (used) inclus : {used_in_scope}  "
                          f"(doit être 0 — ils sont épargnés)")
        self.stdout.write("=" * 60)

        if not o["apply"]:
            self.stdout.write(self.style.WARNING(
                "SIMULATION — rien n'a été supprimé. "
                "Relance avec --apply pour exécuter."))
            return

        ids = list(qs.values_list("pk", flat=True))
        with transaction.atomic():
            LoyaltyPurchaseEvent.objects.filter(
                Q(source_ticket_id__in=ids) | Q(bonus_ticket_id__in=ids)
            ).delete()
            deleted, _by = Ticket.objects.filter(pk__in=ids).delete()
        self.stdout.write(self.style.SUCCESS(
            f"TERMINÉ : {len(ids)} ticket(s) supprimé(s) "
            f"({nb_loyalty} événement(s) fidélité effacé(s))."))
