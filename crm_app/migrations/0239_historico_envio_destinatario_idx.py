from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('crm_app', '0238_qualidade_envio_trava_dia'),
    ]

    operations = [
        migrations.AlterField(
            model_name='historicoenvioqualidade',
            name='destinatario',
            field=models.CharField(db_index=True, max_length=255),
        ),
    ]
