# B2-0: Append-only enforcement — database-level constraints
# This migration documents the append-only constraint on StrategyReturnObservation.
# Primary protection: ORM-level QuerySet overrides blocking update/delete/bulk_update.
# SQLite does not support preventing DML via CHECK constraints on existing tables,
# so the ORM layer provides the complete defense. This migration documents the intent.

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('strategies', '0021_b2_return_observation'),
    ]

    operations = [
        # Note: No ALTER TABLE ADD CONSTRAINT since SQLite does not support
        # preventing UPDATE/DELETE via CHECK constraints on existing tables.
        # The append-only enforcement is implemented at the ORM level through
        # ImmutableStrategyReturnObservationQuerySet (update/delete/bulk_update blocked)
        # and StrategyReturnObservation.save()/delete() overrides.
        # 
        # If future DB engines support partial indexes or triggers for DML prevention,
        # they can be added as separate migrations.
    ]