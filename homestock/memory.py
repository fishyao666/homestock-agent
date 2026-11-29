"""Summarize confirmed purchases from the inventory ledger."""
from collections import Counter
from datetime import datetime, timezone
from statistics import median


def purchase_memory(history, recent_days):
    daily_totals = Counter()
    for event in history:
        if event['kind'] == 'PURCHASE':
            day = datetime.fromisoformat(event['created_at']).astimezone(timezone.utc).date()
            daily_totals[day] += event['delta']

    dates = sorted(daily_totals)
    intervals = [(later - earlier).days for earlier, later in zip(dates, dates[1:])]
    return {
        'purchase_days': len(dates),
        'total_quantity': sum(daily_totals.values()),
        'last_purchase_on_utc': dates[-1].isoformat() if dates else None,
        'interval_samples': len(intervals),
        'median_interval_days': median(intervals) if intervals else None,
        'recent_purchases': [
            {'date_utc': day.isoformat(), 'quantity': daily_totals[day]}
            for day in reversed(dates[-recent_days:])
        ],
    }
