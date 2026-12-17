"""Cost-aware return model, using only the 14:30 snapshot to score each order."""
from dataclasses import dataclass
from itertools import combinations_with_replacement
from statistics import median, pstdev
from math import prod

from strategy import CAPITAL, Signal
from strategy_v4 import cap

EXITS = ('open', '1030')
MODELS = {'linear': .1, 'quadratic': .5}
THRESHOLDS = (0, 10, 25)
N_FEATURES = 14
PAIRS = tuple(combinations_with_replacement(range(N_FEATURES), 2))


@dataclass(frozen=True, slots=True)
class Point:
    signal: Signal
    features: tuple


def features(points):
    signals = [p.signal for p in points]
    if len(signals) < 10:
        return ()
    change = median(s.change for s in signals)
    last = median(s.last for s in signals)
    breadth = sum(s.change > 0 for s in signals)/len(signals)
    result = []
    for p in points:
        s, h = p.signal, p.history
        if h is None or s.price < 12 or s.turnover < 2e8 or s.spread > .06:
            continue
        if size(s) < (200 if s.symbol.startswith('sh.688') else 100):
            continue
        result.append(Point(s, (s.change, s.last, s.position, s.spread, .04/s.price,
                               s.turnover/h.mean_value, h.returns5, h.vol, h.mean_gap,
                               change, last, breadth, s.change-change, s.last-last)))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class History:
    returns5: float
    vol: float
    mean_gap: float
    mean_value: float


def past(history):
    if len(history) != 20 or None in history:
        return None
    close, opening, value = zip(*history, strict=True)
    return History(prod(1+r for r in close[-5:])-1, pstdev(close), sum(opening)/20, sum(value)/20)


def size(signal):
    return int((CAPITAL-100)/cap(signal.price,'150')/100)*100


def rule(kind, sell, threshold):
    return f'{kind}-{sell}-{threshold}'


def candidates():
    return [rule(kind, sell, threshold) for kind in MODELS for sell in EXITS
            for threshold in THRESHOLDS]


def design(z, kind):
    import numpy as np
    if kind == 'linear':
        return z
    if kind == 'quadratic':
        i, j = zip(*PAIRS, strict=True)
        return np.concatenate((z, z[:, i]*z[:, j]), axis=1)
    raise ValueError(kind)


def fit(rows, targets, weights, kind):
    import numpy as np
    x, y, w = (np.asarray(a, dtype=float) for a in (rows, targets, weights))
    if (x.ndim != 2 or x.shape[1]!=N_FEATURES or not len(x) or y.shape!=(len(x),)
            or w.shape!=(len(x),) or not all(np.isfinite(a).all() for a in (x,y,w)) or (w<=0).any()):
        raise ValueError('invalid regression rows')
    w = w/w.sum()
    location = w @ x
    scale = np.sqrt(w @ (x-location)**2)
    scale = np.where(scale>1e-10,scale,1)
    x = design(np.clip((x-location)/scale,-3,3), kind)
    center = w @ x
    x = x-center
    average = float(w @ y)
    gram = x.T @ (x*w[:,None]) + MODELS[kind]*np.eye(x.shape[1])
    beta = np.linalg.solve(gram, x.T @ (w*(y-average)))
    return dict(kind=kind, location=location.tolist(), scale=scale.tolist(),
                center=center.tolist(), beta=beta.tolist(), average=average)


def predict(model, rows):
    import numpy as np
    if not rows:
        return []
    values = np.asarray(rows, dtype=float)
    if values.ndim!=2 or values.shape[1]!=N_FEATURES or not np.isfinite(values).all():
        raise ValueError('invalid prediction rows')
    normalized = np.clip((values-model['location'])/model['scale'],-3,3)
    simulated = (design(normalized,model['kind'])-model['center']) @ model['beta'] + model['average']
    if not np.isfinite(simulated).all():
        raise ValueError('invalid prediction')
    return simulated.tolist()
