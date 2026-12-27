import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
import django
django.setup()

from apps.strategies.models import BacktestResult, StrategyVersion, StrategyReturnObservation
from django.conf import settings

br = BacktestResult.objects.first()
if br:
    print('First BacktestResult:')
    print('  deflated_sharpe:', br.deflated_sharpe)
    print('  deflated_sharpe_multiplicity:', br.deflated_sharpe_multiplicity)

sv = StrategyVersion.objects.first()
if sv:
    print('First StrategyVersion:')
    print('  dsr_trials:', sv.dsr_trials)

print('scipy in INSTALLED_APPS:', 'scipy' in str(settings.INSTALLED_APPS))

# Check that StrategyReturnObservation model exists and is the only one
print('StrategyReturnObservation fields:', [f.name for f in StrategyReturnObservation._meta.get_fields()])

# Check no B2 portfolio models exist
try:
    from apps.portfolio.models import Portfolio, PortfolioMembership
    print('Portfolio model exists (unexpected)')
except ImportError:
    print('Portfolio model does not exist (expected - B2 not implemented)')