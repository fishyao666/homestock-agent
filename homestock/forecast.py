"""Forecast recorded consumption using completed UTC days."""
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from statistics import mean

ALPHA = 0.3
WINDOW = 7
METHODS = ('historical_mean', 'moving_average', 'exponential_smoothing', 'croston')


def daily_rates(values):
    level = values[0]
    for quantity in values[1:]:
        level += ALPHA * (quantity - level)

    observations = [(day, quantity) for day, quantity in enumerate(values) if quantity > 0]
    first, size = observations[0]
    interval = first + 1
    previous = first
    for day, quantity in observations[1:]:
        size += ALPHA * (quantity - size)
        interval += ALPHA * (day - previous - interval)
        previous = day
    return dict(zip(METHODS, (mean(values), mean(values[-WINDOW:]), level, size / interval)))


def forecast(history, today: date, lookback_days: int, horizon_days: int):
    start = today - timedelta(days=lookback_days)
    totals = Counter()
    first_observed = today
    for event in history:
        day = datetime.fromisoformat(event['created_at']).astimezone(timezone.utc).date()
        first_observed = min(first_observed, day)
        if start <= day < today and event['kind'] == 'CONSUME':
            totals[day] -= event['delta']

    start = max(start, first_observed)
    values = [totals[start + timedelta(days=offset)] for offset in range((today - start).days)]
    result = {
        'status': 'INSUFFICIENT_DATA', 'forecast_start_utc': today.isoformat(),
        'observed_days': len(values), 'consumption_days': len(totals),
        'horizon_days': horizon_days, 'backtest_days': 0, 'models': [],
    }
    if len(values) < WINDOW or len(totals) < 2:
        return result

    errors = {method: [] for method in METHODS}
    for index in range(WINDOW, len(values)):
        prefix = values[:index]
        if sum(quantity > 0 for quantity in prefix) < 2:
            continue
        for method, predicted in daily_rates(prefix).items():
            errors[method].append(abs(predicted - values[index]))

    models = []
    for method, rate in daily_rates(values).items():
        misses = errors[method]
        models.append({
            'method': method, 'per_day': round(rate, 4),
            'horizon_quantity': round(rate * horizon_days, 2),
            'one_day_mae': round(mean(misses), 4) if misses else None,
        })
    return dict(result, status='AVAILABLE', backtest_days=len(errors[METHODS[0]]), models=models)
