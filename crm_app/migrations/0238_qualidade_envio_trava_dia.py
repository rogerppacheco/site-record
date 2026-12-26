from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('crm_app', '0237_funil_mailing_status_enviando'),
    ]

    operations = [
        migrations.CreateModel(
            name='QualidadeEnvioTravaDia',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('dia_local', models.DateField(db_index=True)),
                ('destinatario_norm', models.CharField(db_index=True, max_length=20)),
                ('template_nome', models.CharField(blank=True, default='', max_length=120)),
                ('origem', models.CharField(choices=[('AUTO', 'Automático'), ('MANUAL', 'Manual')], default='AUTO', max_length=10)),
                ('status', models.CharField(choices=[('RESERVADO', 'Reservado'), ('ENVIADO', 'Enviado'), ('FALHOU', 'Falhou')], default='RESERVADO', max_length=12)),
                ('criado_em', models.DateTimeField(auto_now_add=True)),
                ('atualizado_em', models.DateTimeField(auto_now=True)),
                ('fatura', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='travas_envio_qualidade', to='crm_app.faturam10')),
            ],
            options={
                'verbose_name': 'Trava diária de envio Qualidade',
                'verbose_name_plural': 'Travas diárias de envio Qualidade',
            },
        ),
        migrations.AddIndex(
            model_name='qualidadeenviotravadia',
            index=models.Index(fields=['destinatario_norm', 'template_nome', 'dia_local'], name='crm_qual_trava_dest_tpl_idx'),
        ),
        migrations.AddConstraint(
            model_name='qualidadeenviotravadia',
            constraint=models.UniqueConstraint(fields=('fatura', 'dia_local'), name='uq_qualidade_envio_fatura_dia'),
        ),
    ]
