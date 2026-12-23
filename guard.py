"""Offline, snapshot-based paper review. No account access or exchange orders."""

import hashlib
import json
import math
import sys
from decimal import Decimal

ROLES = ('news', 'fair', 'book', 'risk', 'size', 'exec', 'audit')


def revision(data):
    snapshot = {key: value for key, value in data.items() if key != 'votes'}
    payload = json.dumps(snapshot, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def number(data, key, low=0, high=None):
    value = data[key]
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(key)
    if value < low or (high is not None and value > high):
        raise ValueError(key)
    return Decimal(str(value))


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('missing text')
    return value.strip()


def votes_valid(votes, digest):
    if not isinstance(votes, dict) or set(votes) != set(ROLES):
        return False
    identities = set()
    for vote in votes.values():
        if vote.get('decision') != 'YES' or vote.get('revision') != digest:
            return False
        text(vote['reason'])
        identities.add(text(vote['id']).casefold())
    return len(identities) == len(ROLES)


def check_day(data, reasons):
    start = number(data, 'day_start')
    equity = number(data, 'equity')
    if min(start, equity) <= 0:
        raise ValueError('equity')
    limit = number(data, 'daily_limit', .15, .20)
    large = 0
    seen = set()
    locked = set(map(text, data['locked_categories']))
    for loss in data['losses']:
        trade = text(loss['trade'])
        stake = number(loss, 'stake')
        amount = number(loss, 'loss')
        if trade in seen or stake <= 0:
            raise ValueError('loss ledger')
        seen.add(trade)
        large += amount * 2 > stake
        if amount * 10 > stake:
            locked.add(text(loss['category']))
    if data['day_locked'] or large >= 2 or start - equity > start * limit:
        reasons.append('HALT_DAY')
    if data['category'] in locked:
        reasons.append('REVIEW_CLASS')
    return equity, sorted(locked), large


def review(data):
    if data.get('stop') is True:
        return {'status': 'EXIT_ONLY', 'reasons': ['STOP'], 'orders_sent': 0}
    reasons = []
    for key in ('proposal', 'market', 'category', 'token'):
        text(data[key])
    for key in ('alerts', 'losses', 'locked_categories'):
        if not isinstance(data[key], list):
            raise ValueError(key)
    for key in ('stop', 'veto', 'day_locked', 'scr_required', 'ledger_ok', 'rules_ok', 'sources_ok', 'stress_ok'):
        if type(data[key]) is not bool:
            raise ValueError(key)
        if key.endswith('_ok') and not data[key]:
            reasons.append(key.upper() + '_REQUIRED')
    if data['veto']:
        reasons.append('VETO')
    if data['alerts']:
        reasons.append('ALERT')
    equity, locks, large = check_day(data, reasons)
    side = data['side']
    if side not in ('BUY', 'SELL'):
        raise ValueError('side')
    number(data, 'horizon_s', 10, 600)
    hold = number(data, 'hold_s')
    bid, ask = (number(data, key, 0, 1) for key in ('bid', 'ask'))
    lower, upper = (number(data, key, 0, 1) for key in ('p_low', 'p_high'))
    quantity = number(data, 'quantity')
    if not 0 < bid < ask < 1 or lower > upper or min(hold, quantity) <= 0:
        raise ValueError('book, horizon or probability range')
    if ask - bid > number(data, 'max_spread', 0, 1):
        reasons.append('SPREAD')
    if quantity > number(data, 'depth'):
        reasons.append('DEPTH')
    if number(data, 'book_age_s') > number(data, 'max_age_s'):
        reasons.append('STALE')
    cost = number(data, 'fee') + number(data, 'slippage')
    initial = number(data, 'gross_initial', 0, 1)
    half = number(data, 'half_life_s')
    latency = number(data, 'latency_s')
    if min(cost, half) <= 0 or ask + cost >= 1 or bid <= cost:
        raise ValueError('cost or half-life: finite positive latency model required')
    deadline = .75 * float(half) * math.log2(float(initial / cost)) if initial > cost else 0
    decayed = float(initial) * 2 ** (-float(latency / half)) - float(cost)
    if deadline <= 0 or float(latency) > deadline or decayed <= 0:
        reasons.append('LATE')
    buying = side == 'BUY'
    threshold = ask + cost if buying else bid - cost
    gross = lower - ask if buying else bid - upper
    edge = gross - cost
    if edge <= 0:
        reasons.append('NO_EDGE')
    if data['scr_required'] and gross <= Decimal('1.3') * cost:
        reasons.append('SCR')
    stake = threshold * quantity
    max_fraction = None
    if buying:
        scale = number(data, 'kelly_scale', .1, .25)
        cap = number(data, 'normal_cap', .05, .10)
        fraction = max(Decimal(0), scale * edge / (1 - threshold) - Decimal('.02'))
        max_fraction = min(cap, fraction)
        if stake > equity * max_fraction or stake > number(data, 'free_cash'):
            reasons.append('SIZE')
        total = number(data, 'open_risk')
        cluster = number(data, 'cluster_risk')
        if cluster > total or cluster + stake > equity * cap or total + stake >= equity * Decimal('.30'):
            reasons.append('EXPOSURE')
    elif number(data, 'owned') < quantity:
        reasons.append('NO_INVENTORY')
    digest = revision(data)
    unanimous = votes_valid(data['votes'], digest)
    if not unanimous:
        rejected = any(vote.get('decision') == 'NO' for vote in data['votes'].values())
        reasons.append('REJECTED' if rejected else 'VOTE_REQUIRED')
    status = 'PAPER_' + side if not reasons else ('WAIT' if reasons == ['VOTE_REQUIRED'] else 'BLOCK')
    metrics = dict(break_even=threshold, net_edge=edge, net_ev=edge * quantity,
                   ev_per_second=edge * quantity / hold, scr=gross / cost,
                   cash_amount=stake, entry_deadline_s=deadline, decayed_edge=decayed)
    if max_fraction is not None:
        metrics['max_fraction'] = max_fraction
    if not all(math.isfinite(value) for value in metrics.values()):
        raise ValueError('nonfinite result')
    return dict(status=status, reasons=reasons, revision=digest, orders_sent=0,
                locked_categories=locks, large_losses=large,
                **{key: float(value) for key, value in metrics.items()})


def evaluate(data):
    try:
        return review(data)
    except (ArithmeticError, KeyError, TypeError, ValueError, AttributeError) as error:
        return {'status': 'BLOCK', 'reasons': ['INVALID_INPUT', str(error)], 'orders_sent': 0}


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key: ' + key)
        result[key] = value
    return result


if __name__ == '__main__':
    try:
        with open(sys.argv[1], encoding='utf-8') as source:
            result = evaluate(json.load(source, object_pairs_hook=unique_pairs))
    except (OSError, IndexError, ValueError) as error:
        result = {'status': 'BLOCK', 'reasons': ['INPUT_FILE', str(error)], 'orders_sent': 0}
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
