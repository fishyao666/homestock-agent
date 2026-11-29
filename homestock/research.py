"""Offline research metrics for labeled receipt and consumption datasets."""
import argparse
import csv
import json
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from statistics import mean

from .decision import ocr_image
from .forecast import METHODS, daily_rates


def normalize_transcript(text):
    return ''.join(unicodedata.normalize('NFKC', text).split())


def edit_distance(expected, observed):
    row = list(range(len(observed) + 1))
    for i, left in enumerate(expected, start=1):
        previous, row = row, [i]
        for j, right in enumerate(observed, start=1):
            row.append(min(row[-1] + 1, previous[j] + 1, previous[j - 1] + (left != right)))
    return row[-1]


def evaluate_receipts(manifest):
    entries = json.loads(manifest.read_text(encoding='utf-8-sig'))
    if not isinstance(entries, list) or not entries:
        raise ValueError('Receipt manifest must contain at least one labeled image')
    results = []
    for entry in entries:
        expected = normalize_transcript(entry['text'])
        if not expected or len(expected) > 12000:
            raise ValueError('Each receipt needs 1 to 12000 reference characters')
        image = manifest.parent / entry['image']
        if image.stat().st_size > 5 * 1024 * 1024:
            raise ValueError(f'Image exceeds 5 MB: {entry["image"]}')
        observed = normalize_transcript(ocr_image(image.read_bytes()))
        distance = edit_distance(expected, observed)
        results.append({'image': entry['image'], 'edits': distance, 'characters': len(expected),
                        'cer': round(distance / len(expected), 6)})
    return {
        'images': len(results),
        'cer': round(sum(row['edits'] for row in results) / sum(row['characters'] for row in results), 6),
        'receipts': results,
    }


def evaluate_consumption(dataset):
    observations = defaultdict(dict)
    with dataset.open(encoding='utf-8-sig', newline='') as stream:
        for row in csv.DictReader(stream):
            sku, day, quantity = row['sku'].strip(), date.fromisoformat(row['date']), int(row['quantity'])
            if not sku or quantity < 0 or day in observations[sku]:
                raise ValueError('Require one nonnegative quantity per SKU and date')
            observations[sku][day] = quantity
    if not observations:
        raise ValueError('Consumption dataset is empty')

    results = []
    for sku, by_day in sorted(observations.items()):
        days = sorted(by_day)
        if any(later - earlier != timedelta(days=1) for earlier, later in zip(days, days[1:])):
            raise ValueError(f'Provide consecutive labeled dates, including zero-consumption dates: {sku}')
        values = [by_day[day] for day in days]
        errors = {method: [] for method in METHODS}
        for index in range(7, len(values)):
            history = values[max(0, index - 60):index]
            if sum(quantity > 0 for quantity in history) < 2:
                continue
            for method, rate in daily_rates(history).items():
                errors[method].append(abs(rate - values[index]))
        results.append({
            'sku': sku, 'labeled_days': len(days),
            'test_days': len(errors[METHODS[0]]),
            'mae': {method: round(mean(values), 6) if values else None
                    for method, values in errors.items()},
        })
    return {'skus': results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kind', choices=('receipts', 'consumption'))
    parser.add_argument('dataset', type=Path)
    arguments = parser.parse_args()
    evaluate = evaluate_receipts if arguments.kind == 'receipts' else evaluate_consumption
    try:
        print(json.dumps(evaluate(arguments.dataset), ensure_ascii=True, indent=2))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
