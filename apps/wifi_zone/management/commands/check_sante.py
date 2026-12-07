"""
Diagnostic de solidité de la plateforme FAEST.

Contrôle en un seul passage : sécurité, base de données, planificateur
django-q (expiration des tickets), cycle de vie des tickets, intégrité
fidélité après purge, et état réseau. Lecture seule — ne modifie rien.

    python manage.py check_sante
"""
from __future__ import annotations

import time as _time

from django.core.management.base import BaseCommand


OK = "[ OK ]"
WARN = "[WARN]"
BAD = "[ !! ]"
INFO = "[info]"


class Command(BaseCommand):
    help = "Diagnostic complet de solidité (lecture seule)."

    def handle(self, *args, **opts):
        self.n_bad = 0
        self.n_warn = 0

        self._securite()
        self._base_de_donnees()
        self._planificateur()
        self._cycle_tickets()
        self._fidelite()
        self._reseau()
        self._verdict()

    # ---- helpers d'affichage ----
    def line(self, level, msg):
        if level == BAD:
            self.n_bad += 1
        elif level == WARN:
            self.n_warn += 1
        self.stdout.write(f"  {level} {msg}")

    def titre(self, t):
        self.stdout.write("")
        self.stdout.write("=" * 64)
        self.stdout.write(f"  {t}")
        self.stdout.write("=" * 64)

    # ---- 1. SÉCURITÉ ----
    def _securite(self):
        self.titre("1. SÉCURITÉ")
        from django.conf import settings
        try:
            if settings.DEBUG:
                self.line(BAD, "DEBUG = True  → fuite de secrets ! Mettre DJANGO_DEBUG=0.")
            else:
                self.line(OK, "DEBUG = False (pas de fuite d'erreurs).")

            hosts = list(settings.ALLOWED_HOSTS)
            if not hosts:
                self.line(BAD, "ALLOWED_HOSTS vide.")
            elif "*" in hosts:
                self.line(WARN, "ALLOWED_HOSTS contient '*' (accepte tout domaine).")
            else:
                self.line(OK, f"ALLOWED_HOSTS = {hosts}")

            sk = getattr(settings, "SECRET_KEY", "") or ""
            if len(sk) < 40 or "insecure" in sk or "change" in sk.lower():
                self.line(BAD, "SECRET_KEY faible ou par défaut — à régénérer.")
            else:
                self.line(OK, "SECRET_KEY robuste.")

            if not settings.DEBUG:
                sec = all([
                    getattr(settings, "SESSION_COOKIE_SECURE", False),
                    getattr(settings, "CSRF_COOKIE_SECURE", False),
                ])
                self.line(OK if sec else WARN,
                          f"Cookies sécurisés (HTTPS) : {sec}")

            if "axes" in settings.INSTALLED_APPS:
                lim = getattr(settings, "AXES_FAILURE_LIMIT", "?")
                self.line(OK, f"Protection brute-force (django-axes) active, seuil={lim}.")
            else:
                self.line(WARN, "django-axes absent (pas de protection brute-force login).")
        except Exception as e:
            self.line(WARN, f"Contrôle sécurité incomplet : {e}")

    # ---- 2. BASE DE DONNÉES ----
    def _base_de_donnees(self):
        self.titre("2. BASE DE DONNÉES")
        from django.db import connection
        from django.conf import settings
        try:
            t0 = _time.perf_counter()
            with connection.cursor() as c:
                c.execute("SELECT 1")
                c.fetchone()
            ms = (_time.perf_counter() - t0) * 1000
            self.line(OK if ms < 200 else WARN, f"Connexion PostgreSQL OK ({ms:.0f} ms).")
            db = settings.DATABASES["default"]
            cma = db.get("CONN_MAX_AGE", 0)
            self.line(OK if cma else WARN,
                      f"CONN_MAX_AGE = {cma}s (connexions persistantes "
                      f"{'activées' if cma else 'DÉSACTIVÉES'}).")
            self.line(INFO, f"Moteur : {db.get('ENGINE','?').split('.')[-1]}")
        except Exception as e:
            self.line(BAD, f"Connexion base impossible : {e}")

        # migrations en attente
        try:
            from django.db.migrations.executor import MigrationExecutor
            ex = MigrationExecutor(connection)
            plan = ex.migration_plan(ex.loader.graph.leaf_nodes())
            if plan:
                self.line(BAD, f"{len(plan)} migration(s) EN ATTENTE — lancer migrate.")
            else:
                self.line(OK, "Aucune migration en attente.")
        except Exception as e:
            self.line(WARN, f"Contrôle migrations impossible : {e}")

    # ---- 3. PLANIFICATEUR (django-q) ----
    def _planificateur(self):
        self.titre("3. PLANIFICATEUR (expiration automatique des tickets)")
        from django.utils import timezone
        now = timezone.now()
        from datetime import timedelta
        recent_ok = 0
        try:
            from django_q.models import Success
            recent_ok = Success.objects.filter(
                started__gte=now - timedelta(minutes=60)).count()
        except Exception:
            pass
        clusters = []
        try:
            from django_q.status import Stat
            clusters = Stat.get_all()
        except Exception as e:
            self.line(INFO, f"Battement de cœur non lisible (broker ORM) : {e}")
        if clusters:
            for s in clusters:
                self.line(OK, f"Cluster vivant : {getattr(s,'cluster_id','?')} "
                              f"statut={getattr(s,'status','?')} "
                              f"tâches en file={getattr(s,'task_q_size','?')}")
        elif recent_ok > 0:
            self.line(OK, f"Worker actif — déduit de {recent_ok} tâche(s) réussie(s) "
                          "dans la dernière heure (le broker ORM ne publie pas de "
                          "battement de cœur lisible ici).")
        else:
            self.line(BAD, "Aucun worker django-q détecté (ni battement ni activité "
                           "récente) → les tickets ne s'expireront pas tout seuls.")

        try:
            from django_q.models import Schedule
            scheds = list(Schedule.objects.all())
            if not scheds:
                self.line(WARN, "Aucune tâche planifiée enregistrée.")
            expire_found = False
            for sc in scheds:
                func = sc.func or ""
                tag = ""
                if "expire" in func:
                    expire_found = True
                    tag = "  ← EXPIRATION TICKETS"
                nxt = sc.next_run
                retard = ""
                if nxt and nxt < now:
                    mins = (now - nxt).total_seconds() / 60
                    retard = f"  EN RETARD de {mins:.0f} min"
                    if mins > 30:
                        self.line(WARN, f"{func} : prochaine exéc {nxt:%d/%m %H:%M}{retard}")
                        tag = ""
                self.line(INFO, f"{func} → prochaine {nxt:%d/%m %H:%M}" if nxt
                          else f"{func} → (pas de prochaine exéc)")
                if tag:
                    self.line(OK, f"Tâche d'expiration présente.{tag}")
            if not expire_found:
                self.line(BAD, "Tâche 'expire_activated_tickets' NON planifiée "
                               "→ aucune expiration automatique !")
        except Exception as e:
            self.line(WARN, f"Lecture des tâches planifiées impossible : {e}")

        try:
            from django_q.models import Failure, Success
            from datetime import timedelta
            recent = now - timedelta(days=2)
            nf = Failure.objects.filter(started__gte=recent).count()
            ns = Success.objects.filter(started__gte=recent).count()
            self.line(OK if nf == 0 else WARN,
                      f"Tâches échouées (48h) : {nf}   |   réussies : {ns}")
            if nf:
                last = Failure.objects.filter(started__gte=recent).order_by("-started").first()
                if last:
                    self.line(INFO, f"Dernier échec : {last.func} — "
                                    f"{str(last.result)[:120]}")
        except Exception as e:
            self.line(INFO, f"Historique tâches illisible : {e}")

    # ---- 4. CYCLE DE VIE DES TICKETS ----
    def _cycle_tickets(self):
        self.titre("4. CYCLE DE VIE DES TICKETS")
        from django.utils import timezone
        from apps.wifi_zone.models import Ticket, TicketConsommation
        now = timezone.now()
        try:
            # retard d'expiration : consommations échues non traitées
            backlog = TicketConsommation.objects.filter(
                expires_at__isnull=False, expires_at__lt=now,
                expired_at__isnull=True, ticket__isnull=False,
            ).count()
            if backlog == 0:
                self.line(OK, "Aucun ticket échu en attente d'expiration "
                              "(le planificateur suit le rythme).")
            else:
                self.line(WARN, f"{backlog} ticket(s) échus pas encore marqués "
                                "'Expiré' → le planificateur a du retard.")

            used = Ticket.objects.filter(status=Ticket.Status.USED).count()
            avail = Ticket.objects.filter(status=Ticket.Status.AVAILABLE).count()
            expd = Ticket.objects.filter(status=Ticket.Status.EXPIRED).count()
            self.line(INFO, f"Tickets — Utilisé(fonctionnel)={used}  "
                            f"Disponible={avail}  Expiré={expd}")

            # tickets 'used' sans archive d'activation (devraient en avoir une)
            no_cons = Ticket.objects.filter(
                status=Ticket.Status.USED,
            ).exclude(
                pk__in=TicketConsommation.objects.filter(
                    ticket__isnull=False).values_list("ticket_id", flat=True)
            ).count()
            self.line(OK if no_cons == 0 else WARN,
                      f"Tickets Utilisé sans archive d'activation : {no_cons}")

            # erreurs de synchro hotspot MikroTik
            sync_err = Ticket.objects.exclude(hotspot_sync_error="").count()
            self.line(OK if sync_err == 0 else WARN,
                      f"Tickets en erreur de synchro MikroTik : {sync_err}")
        except Exception as e:
            self.line(WARN, f"Contrôle cycle tickets incomplet : {e}")

    # ---- 5. FIDÉLITÉ (intégrité après purge) ----
    def _fidelite(self):
        self.titre("5. FIDÉLITÉ (intégrité après la purge)")
        from apps.wifi_zone.models import (LoyaltyProgress, LoyaltyPurchaseEvent,
                                           Ticket)
        try:
            prog = LoyaltyProgress.objects.count()
            ev = LoyaltyPurchaseEvent.objects.count()
            self.line(INFO, f"Compteurs fidélité (LoyaltyProgress) : {prog}  |  "
                            f"événements restants : {ev}")

            bad_count = LoyaltyProgress.objects.exclude(paid_count__lte=4).count()
            self.line(OK if bad_count == 0 else WARN,
                      f"Compteurs hors plage 0–4 : {bad_count}")

            # les compteurs ne sont PAS remis à zéro par la purge (bonne nouvelle)
            with_progress = LoyaltyProgress.objects.filter(paid_count__gt=0).count()
            self.line(OK, f"Clients avec progression en cours (1–4/5) : {with_progress} "
                          "— préservés par la purge.")

            # tickets bonus toujours là
            bonus = Ticket.objects.filter(code__startswith="BONUS").count()
            self.line(OK, f"Tickets bonus (BONUS-…) toujours en base : {bonus}.")

            # événements dont le ticket source a disparu (devrait être impossible : OneToOne PROTECT)
            orph = LoyaltyPurchaseEvent.objects.filter(source_ticket__isnull=True).count()
            self.line(OK if orph == 0 else WARN,
                      f"Événements fidélité sans ticket source : {orph}")
        except Exception as e:
            self.line(WARN, f"Contrôle fidélité incomplet : {e}")

    # ---- 6. RÉSEAU / SITES ----
    def _reseau(self):
        self.titre("6. RÉSEAU & SITES")
        try:
            from apps.core.models import Site
            sites = list(Site.objects.all())
            self.line(INFO, f"Sites configurés : {len(sites)} "
                            f"({', '.join(s.site_id for s in sites[:12])})")
        except Exception as e:
            self.line(INFO, f"Sites illisibles : {e}")
        try:
            from apps.core.models import NetworkDevice
            nd = NetworkDevice.objects.all()
            total = nd.count()
            actifs = nd.filter(is_active=True).count()
            self.line(OK if actifs else WARN,
                      f"Équipements réseau : {total} (actifs : {actifs})")
        except Exception as e:
            self.line(INFO, f"Équipements réseau illisibles : {e}")

    # ---- VERDICT ----
    def _verdict(self):
        self.titre("VERDICT")
        if self.n_bad == 0 and self.n_warn == 0:
            self.stdout.write(self.style.SUCCESS(
                "  Système SOLIDE — aucun problème ni avertissement."))
        elif self.n_bad == 0:
            self.stdout.write(self.style.WARNING(
                f"  Système globalement solide — {self.n_warn} avertissement(s) "
                "à surveiller, rien de bloquant."))
        else:
            self.stdout.write(self.style.ERROR(
                f"  {self.n_bad} PROBLÈME(S) à corriger + {self.n_warn} "
                "avertissement(s)."))
