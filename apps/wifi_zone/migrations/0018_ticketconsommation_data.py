from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("wifi_zone", "0017_loyaltypurchaseevent_client_celebrated_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="ticketconsommation",
            name="bytes_in",
            field=models.BigIntegerField(
                default=0,
                help_text="Cumul des octets envoyés par le client, relevé sur le MikroTik.",
                verbose_name="Octets reçus du client (upload)",
            ),
        ),
        migrations.AddField(
            model_name="ticketconsommation",
            name="bytes_out",
            field=models.BigIntegerField(
                default=0,
                help_text="Cumul des octets reçus par le client, relevé sur le MikroTik.",
                verbose_name="Octets envoyés au client (download)",
            ),
        ),
        migrations.AddField(
            model_name="ticketconsommation",
            name="data_synced_at",
            field=models.DateTimeField(
                blank=True,
                null=True,
                help_text="Dernière synchro de la consommation data depuis le MikroTik.",
                verbose_name="Dernier relevé data",
            ),
        ),
    ]
