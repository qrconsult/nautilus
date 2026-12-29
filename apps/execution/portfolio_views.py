"""B2 portfolios UI (stage 1–4): read-only /portfolios/ page, operator
allocation API (M1–M4 via PortfolioService with explicit confirmation) and
portfolio-level PAPER API (compute-on-read, no real orders).

All pages require login; allocation additionally requires the
`strategies.add_portfolio` permission. No LIVE, no scheduler, no real
orders, no production operations.
"""

import json

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from apps.strategies.models import (
    ImmutableVersionError,
    Portfolio,
    QuantitativeGateError,
    StrategyVersion,
)
from apps.strategies.portfolio_alloc import (
    ConstraintViolationError,
    InsufficientOverlapError,
    InvalidObservationError,
    ZeroVarianceError,
)
from apps.strategies.portfolio_paper import (
    PortfolioPaperError,
    portfolio_paper_snapshot,
)
from apps.strategies.portfolio_service import PortfolioService

DOMAIN_ERRORS = (
    ConstraintViolationError,
    InsufficientOverlapError,
    InvalidObservationError,
    ZeroVarianceError,
    ImmutableVersionError,
    QuantitativeGateError,
    PortfolioPaperError,
    ValueError,
)


@login_required
def portfolios_view(request):
    """Read-only portfolios page with operator allocation form and PAPER
    snapshots (best-effort per portfolio; failures stay fail-closed).

    Owner-scoped (M-10 Phase A): staff see all portfolios (including
    legacy owner=NULL rows); non-staff see only portfolios they own.
    Legacy owner=NULL rows are hidden from non-staff (fail-closed).
    """
    if request.user.is_staff:
        portfolios = Portfolio.objects.all().order_by('id')
    else:
        portfolios = Portfolio.objects.filter(
            owner_id=request.user.id
        ).order_by('id')
    portfolios = portfolios.prefetch_related(
        'memberships__strategy_version__strategy', 'events'
    )
    items = []
    for portfolio in portfolios:
        try:
            paper = portfolio_paper_snapshot(portfolio)
            paper_error = None
        except DOMAIN_ERRORS:
            paper = None
            paper_error = 'PAPER data unavailable (fail-closed)'
        items.append({
            'portfolio': portfolio,
            'paper': paper,
            'paper_error': paper_error,
        })
    versions = (
        StrategyVersion.objects.filter(
            status__in=[StrategyVersion.STATUS_PASSED,
                        StrategyVersion.STATUS_ACTIVE]
        )
        .select_related('strategy')
        .order_by('strategy__key', 'version_number')
    )
    return render(request, 'portfolios.html', {
        'items': items,
        'versions': versions,
        'nav_active': 'portfolios',
    })


@login_required
@require_POST
def api_portfolios_allocate(request):
    """Operator allocation: JSON {portfolio_id, version_ids, method,
    confirm}. Requires strategies.add_portfolio permission and explicit
    confirmation; unknown methods are rejected by PortfolioService."""
    if not request.user.has_perm('strategies.add_portfolio'):
        return JsonResponse(
            {'error': 'permission denied: strategies.add_portfolio'},
            status=403,
        )
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'invalid JSON body'}, status=400)
    from apps.core.spa_shell import check_mutation_gate
    gate_resp = check_mutation_gate(
        request, "portfolios_allocate", payload=payload,
    )
    if gate_resp is not None:
        return gate_resp
    if not payload.get('confirm'):
        return JsonResponse(
            {'error': 'confirmation required: confirm=true'}, status=400
        )
    portfolio = Portfolio.objects.filter(pk=payload.get('portfolio_id')).first()
    if portfolio is None:
        return JsonResponse({'error': 'portfolio not found'}, status=404)
    # Owner-scoped access control (M-10 Phase A): non-staff can only
    # allocate portfolios they own; legacy owner=NULL rows are hidden
    # from non-staff (fail-closed). Staff can allocate any portfolio.
    if not request.user.is_staff:
        if portfolio.owner_id is None or portfolio.owner_id != request.user.id:
            return JsonResponse(
                {'error': 'portfolio not found or access denied'},
                status=404,
            )
    versions = list(
        StrategyVersion.objects.filter(
            pk__in=payload.get('version_ids') or []
        ).select_related('strategy')
    )
    if not versions:
        return JsonResponse({'error': 'no versions selected'}, status=400)
    try:
        result = PortfolioService.allocate(
            portfolio, versions, payload.get('method'), actor=request.user
        )
    except DOMAIN_ERRORS as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    return JsonResponse({
        'ok': True,
        'method': result['method'],
        'weights_pct': [str(p) for p in result['weights_pct']],
        'event_id': result['event'].pk,
    })


@login_required
@require_GET
def api_portfolios_paper(request, portfolio_id):
    """Portfolio-level PAPER snapshot (virtual positions, trades, P&L and
    equity history). Compute-on-read: never writes to the database.

    Owner-scoped (M-10 Phase A): staff can access all portfolios;
    non-staff can access only portfolios they own. Legacy owner=NULL
    rows return 404 for non-staff (fail-closed).
    """
    portfolio = get_object_or_404(Portfolio, pk=portfolio_id)
    if not request.user.is_staff:
        if portfolio.owner_id is None or portfolio.owner_id != request.user.id:
            return JsonResponse(
                {'error': 'portfolio not found or access denied'},
                status=404,
            )
    try:
        snapshot = portfolio_paper_snapshot(portfolio)
    except DOMAIN_ERRORS as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    return JsonResponse(snapshot)
